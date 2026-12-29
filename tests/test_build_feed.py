import csv
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import build_feed  # noqa: E402

CONFIG = json.loads((ROOT / "config.json").read_text())
HEADER = ["Published (Jamaica)", "Report title", "Full report", "Alexa summary", "Status"]
SITE = "https://example.github.io/andrews-cyber-brief/"
SUMMARY = ("Andrew, today's priority is a sample vulnerability.\n\nWhat changed: a vendor shipped a fix. "
           "Why it matters: Caribbean and LATAM enterprise customers run this product widely. "
           "Your three actions are: first, patch. Second, hunt. Third, brief account teams. ") * 2
NOW = datetime(2026, 11, 23, 6, 10, tzinfo=ZoneInfo("America/Jamaica"))


def make_csv(rows, header=HEADER):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue()


def row(date, title=None, summary=SUMMARY, status="PUBLISHED"):
    return [date, title or f"Cyber Trend Watcher {date[:10]}", "Full report text", summary, status]


class SelectionTests(unittest.TestCase):
    def test_picks_newest_published_row_regardless_of_order(self):
        text = make_csv([row("2026-11-22 06:13"), row("2026-11-23 05:55"), row("2026-11-21 05:41")])
        self.assertEqual(build_feed.select_latest(text, CONFIG, NOW)["title"], "Cyber Trend Watcher 2026-11-23")

    def test_skips_incomplete_draft_and_future_rows(self):
        text = make_csv([
            row("2026-11-22 06:13"),
            row("2026-11-23 05:55", status="DRAFT"),
            row("2026-11-23 05:56", summary="Too short."),
            row("2026-11-23 05:57", summary=""),
            row("not a date"),
            row("2026-11-24 05:55"),  # future
        ])
        self.assertEqual(build_feed.select_latest(text, CONFIG, NOW)["title"], "Cyber Trend Watcher 2026-11-22")

    def test_empty_sheet_fails(self):
        with self.assertRaises(build_feed.FeedError):
            build_feed.select_latest(make_csv([]), CONFIG, NOW)

    def test_missing_column_fails_with_names(self):
        with self.assertRaisesRegex(build_feed.FeedError, "Alexa summary"):
            build_feed.select_latest(make_csv([row("2026-11-23 05:55")[:3]], HEADER[:3]), CONFIG, NOW)

    def test_stale_briefing_fails(self):
        with self.assertRaisesRegex(build_feed.FeedError, "older than"):
            build_feed.select_latest(make_csv([row("2026-11-10 06:00")]), CONFIG, NOW)


class ItemTests(unittest.TestCase):
    def test_item_fields_and_jamaica_time(self):
        briefing = build_feed.select_latest(make_csv([row("2026-11-23 05:55")]), CONFIG, NOW)
        item = build_feed.build_item(briefing, SITE)
        self.assertEqual(item["updateDate"], "2026-11-23T10:55:00Z")  # Jamaica is UTC-5, no DST
        self.assertTrue(item["uid"].startswith("urn:uuid:"))
        self.assertEqual(set(item), {"uid", "updateDate", "titleText", "mainText", "redirectionUrl"})
        self.assertNotIn("\n", item["mainText"])

    def test_identity_is_stable_across_builds(self):
        text = make_csv([row("2026-11-23 05:55")])
        a = build_feed.build_item(build_feed.select_latest(text, CONFIG, NOW), SITE)
        later = datetime(2026, 11, 23, 14, 0, tzinfo=ZoneInfo("America/Jamaica"))
        b = build_feed.build_item(build_feed.select_latest(text, CONFIG, later), SITE)
        self.assertEqual(a, b)

    def test_markup_removed_and_long_text_cut_at_sentence(self):
        cleaned = build_feed.clean_spoken_text("<b>Bold</b> start.\n\n" + "A full sentence here. " * 400)
        self.assertNotIn("<", cleaned)
        self.assertLessEqual(len(cleaned), 4500)
        self.assertTrue(cleaned.endswith("."))


class FetchTests(unittest.TestCase):
    def test_login_page_is_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            page = Path(d) / "login.html"
            page.write_text("<!DOCTYPE html><html><body>Sign in</body></html>")
            with self.assertRaisesRegex(build_feed.FeedError, "web page"):
                build_feed.fetch_csv(page.as_uri())

    def test_unreachable_sheet_is_reported(self):
        with self.assertRaisesRegex(build_feed.FeedError, "Could not download"):
            build_feed.fetch_csv("file:///nonexistent/sheet.csv")


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
            os.environ.pop(name, None)

    def run_main(self, csv_text, out, now=NOW):
        src = Path(out).parent / "sheet.csv"
        src.write_text(csv_text, encoding="utf-8")
        return build_feed.main(["--site-url", SITE, "--csv-file", str(src), "--out", out, "--now", now.isoformat()])

    def test_writes_feed_then_reports_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            out = str(Path(d) / "briefing.json")
            self.assertEqual(self.run_main(make_csv([row("2026-11-23 05:55")]), out), 0)
            feed = json.loads(Path(out).read_text())
            self.assertEqual(len(feed), 1)
            before = Path(out).stat().st_mtime_ns
            self.assertEqual(self.run_main(make_csv([row("2026-11-23 05:55")]), out), 0)
            self.assertEqual(Path(out).stat().st_mtime_ns, before)

    def test_bad_input_keeps_last_valid_feed(self):
        with tempfile.TemporaryDirectory() as d:
            out = str(Path(d) / "briefing.json")
            self.run_main(make_csv([row("2026-11-23 05:55")]), out)
            good = Path(out).read_text()
            self.assertEqual(self.run_main(make_csv([]), out), 1)
            self.assertEqual(self.run_main("not,a,briefing\n1,2,3\n", out), 1)
            self.assertEqual(Path(out).read_text(), good)

    def test_missing_todays_briefing_is_flagged_but_feed_kept(self):
        with tempfile.TemporaryDirectory() as d:
            out = str(Path(d) / "briefing.json")
            late = datetime(2026, 11, 23, 7, 0, tzinfo=ZoneInfo("America/Jamaica"))
            self.assertEqual(self.run_main(make_csv([row("2026-11-22 06:13")]), out, late), 3)
            self.assertIn("2026-11-22", Path(out).read_text())


LESSON_HEADER = ["uid", "updateDate", "titleText", "mainText", "redirectionUrl"]
LESSON_TEXT = ("Good morning, Andrew. Welcome to your Daily Business Edge. Today's story is about a deal. "
               "The lesson for customer conversations: acknowledge, clarify, then stop. ") * 3


def lesson_row(uid, stamp, title="The Deal", text=LESSON_TEXT, link="https://example.com/story"):
    return [uid, stamp, title, text, link]


class LessonTests(unittest.TestCase):
    def setUp(self):
        for name in ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
            os.environ.pop(name, None)

    def test_picks_newest_and_normalises_date(self):
        text = make_csv([lesson_row("a", "2026-11-22T18:00:00.0Z"),
                         lesson_row("b", "2026-11-23T10:07:54.0Z", title="Newest")], LESSON_HEADER)
        item = build_feed.select_lesson(text, CONFIG, NOW, SITE)[0]
        self.assertEqual((item["uid"], item["titleText"], item["updateDate"]), ("b", "Newest", "2026-11-23T10:07:54Z"))
        self.assertEqual(item["redirectionUrl"], "https://example.com/story")

    def test_skips_incomplete_and_future_rows(self):
        text = make_csv([lesson_row("ok", "2026-11-22T18:00:00Z"),
                         lesson_row("", "2026-11-23T09:00:00Z"),
                         lesson_row("short", "2026-11-23T09:00:00Z", text="Hi."),
                         lesson_row("nodate", "yesterday"),
                         lesson_row("future", "2026-11-25T09:00:00Z")], LESSON_HEADER)
        self.assertEqual(build_feed.select_lesson(text, CONFIG, NOW, SITE)[0]["uid"], "ok")

    def test_non_https_link_falls_back_to_site(self):
        text = make_csv([lesson_row("a", "2026-11-23T09:00:00Z", link="http://x.example")], LESSON_HEADER)
        self.assertEqual(build_feed.select_lesson(text, CONFIG, NOW, SITE)[0]["redirectionUrl"], SITE)

    def test_missing_columns_stale_and_empty_fail(self):
        for text in (make_csv([["x"]], ["uid"]),
                     make_csv([lesson_row("old", "2026-11-01T09:00:00Z")], LESSON_HEADER),
                     make_csv([], LESSON_HEADER)):
            with self.assertRaises(build_feed.FeedError):
                build_feed.select_lesson(text, CONFIG, NOW, SITE)

    def test_short_lesson_stays_one_item_with_original_uid(self):
        text = make_csv([lesson_row("ep1", "2026-11-23T09:00:00Z")], LESSON_HEADER)
        items = build_feed.select_lesson(text, CONFIG, NOW, SITE)
        self.assertEqual([i["uid"] for i in items], ["ep1"])

    def test_long_lesson_split_into_ordered_parts(self):
        story = "\n".join(f"Paragraph {n}. " + "This sentence explains the lesson in detail. " * 40 for n in range(5))
        quiz = ("Question: what should you do first?\nA) Argue\nB) Acknowledge the concern\nC) Change the topic\n"
                "D) Offer a discount\nThe answer is B, acknowledge the concern")
        text = make_csv([lesson_row("ep2", "2026-11-23T09:00:00Z", title="Four Parts", text=story + "\n" + quiz)],
                        LESSON_HEADER)
        items = build_feed.select_lesson(text, CONFIG, NOW, SITE)
        self.assertGreater(len(items), 1)
        self.assertLessEqual(len(items), 5)
        self.assertEqual(items[0]["uid"], "ep2-part1")
        self.assertEqual(items[1]["titleText"], f"Four Parts (Part 2 of {len(items)})")
        self.assertTrue(items[1]["mainText"].startswith(f"Part 2 of {len(items)}. "))
        dates = [i["updateDate"] for i in items]
        self.assertEqual(dates, sorted(dates, reverse=True))   # Alexa plays newest first
        self.assertEqual(len(set(i["uid"] for i in items)), len(items))
        for item in items:
            self.assertLessEqual(len(item["mainText"]), 4500)
        spoken = " ".join(i["mainText"] for i in items)
        for option in ("A) Argue.", "B) Acknowledge the concern.", "C) Change the topic.", "D) Offer a discount."):
            self.assertIn(option, spoken)
        self.assertIn("The answer is B", items[-1]["mainText"])

    def test_marked_parts_split_exactly_at_markers(self):
        body = "\n---\n".join(f"Part {n} teaching. " + "Detail sentence. " * 20 + f"\nQuestion {n}: which?\nA) one\nB) two\nC) three\nD) four"
                              for n in range(1, 5))
        text = make_csv([lesson_row("ep3", "2026-11-23T09:00:00Z", title="Marked", text=body)], LESSON_HEADER)
        items = build_feed.select_lesson(text, CONFIG, NOW, SITE)
        self.assertEqual(len(items), 4)
        for n, item in enumerate(items, start=1):
            self.assertIn(f"Question {n}: which?", item["mainText"])
            self.assertTrue(item["mainText"].rstrip().endswith("D) four."))
            self.assertNotIn("---", item["mainText"])

    def test_lesson_longer_than_five_parts_keeps_last_valid(self):
        huge = "A long sentence that keeps going for the test. " * 600
        text = make_csv([lesson_row("big", "2026-11-23T09:00:00Z", text=huge)], LESSON_HEADER)
        with self.assertRaisesRegex(build_feed.FeedError, "at most 5"):
            build_feed.select_lesson(text, CONFIG, NOW, SITE)

    def test_failure_keeps_last_lesson(self):
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "lesson.csv", str(Path(d) / "lesson.json")
            args = ["--feed", "lesson", "--site-url", SITE, "--csv-file", str(src), "--out", out, "--now", NOW.isoformat()]
            src.write_text(make_csv([lesson_row("a", "2026-11-23T09:00:00Z")], LESSON_HEADER))
            self.assertEqual(build_feed.main(args), 0)
            good = Path(out).read_text()
            src.write_text(make_csv([], LESSON_HEADER))
            self.assertEqual(build_feed.main(args), 1)
            self.assertEqual(Path(out).read_text(), good)


if __name__ == "__main__":
    unittest.main()
