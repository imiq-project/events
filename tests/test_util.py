"""
Tests for events/util.py: fetch (retry/backoff),
normalize, standardize_iso, parse_time_range.

fetch() takes the HTTP session as an argument, so these use a mock session
instead of the `responses` library: it lets a test make session.get raise a
connection-level exception, which a canned HTTP response can't express.
"""
from unittest import TestCase, mock

import requests

from events import util
from events.util import (
    fetch,
    normalize,
    parse_time_range,
    standardize_iso,
)


def make_response(status=200, text=""):
    r = mock.Mock()
    r.status_code = status
    r.text = text
    return r


class FetchTest(TestCase):

    def setUp(self):
        patcher = mock.patch("events.util.time.sleep", return_value=None)
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def test_200_returns_text_and_forces_utf8(self):
        resp = make_response(200, text="<html>ok</html>")
        session = mock.Mock()
        session.get.return_value = resp
        self.assertEqual(fetch("https://x.com/a", session), "<html>ok</html>")
        self.assertEqual(resp.encoding, "utf-8")
        self.sleep.assert_not_called()

    def test_non_retryable_status_returns_none_after_one_call(self):
        session = mock.Mock()
        session.get.return_value = make_response(404)
        self.assertIsNone(fetch("https://x.com/a", session))
        self.assertEqual(session.get.call_count, 1)
        self.sleep.assert_not_called()

    def test_retryable_status_is_retried_then_succeeds(self):
        session = mock.Mock()
        session.get.side_effect = [make_response(503), make_response(200, text="ok")]
        self.assertEqual(fetch("https://x.com/a", session), "ok")
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(self.sleep.call_count, 1)

    def test_every_retryable_status_code_is_retried(self):
        for status in (429, 502, 503, 504):
            with self.subTest(status=status):
                session = mock.Mock()
                session.get.side_effect = [make_response(status), make_response(200, text="ok")]
                self.assertEqual(fetch("https://x.com/a", session), "ok")

    def test_exhausting_all_attempts_returns_none_and_logs_an_error(self):
        session = mock.Mock()
        session.get.return_value = make_response(503)
        with self.assertLogs(level="ERROR") as logs:
            self.assertIsNone(fetch("https://x.com/a", session))
        self.assertEqual(session.get.call_count, util._RETRY_ATTEMPTS)
        self.assertIn("All 4 attempts failed", logs.output[0])

    def test_connection_error_is_retried_then_succeeds(self):
        # A raised RequestException (timeout, DNS failure, refused
        # connection) takes a different branch from a bad status code.
        session = mock.Mock()
        session.get.side_effect = [requests.ConnectionError("boom"), make_response(200, text="ok")]
        self.assertEqual(fetch("https://x.com/a", session), "ok")
        self.assertEqual(session.get.call_count, 2)
        self.assertEqual(self.sleep.call_count, 1)

    def test_connection_error_on_every_attempt_returns_none(self):
        session = mock.Mock()
        session.get.side_effect = requests.Timeout("slow")
        with self.assertLogs(level="WARNING") as logs:
            self.assertIsNone(fetch("https://x.com/a", session))
        self.assertEqual(session.get.call_count, util._RETRY_ATTEMPTS)
        self.assertEqual(self.sleep.call_count, util._RETRY_ATTEMPTS)
        self.assertTrue(any("Request error (slow)" in line for line in logs.output))

    def test_logged_wait_matches_the_duration_actually_slept(self):
        # Regression: the log line used to print a number that was never
        # passed to time.sleep().
        session = mock.Mock()
        session.get.side_effect = [make_response(503), make_response(200, text="ok")]
        with mock.patch("events.util.random.uniform", return_value=0.0):
            with self.assertLogs(level="WARNING") as logs:
                fetch("https://x.com/a", session)
        slept = self.sleep.call_args[0][0]
        self.assertTrue(any(f"retrying in {slept:.0f}s" in line for line in logs.output))


class NormalizeTest(TestCase):

    def test_lowercases_strips_accents_and_collapses_whitespace(self):
        self.assertEqual(normalize("  Café   Zürich \n"), "cafe zurich")

    def test_empty_string(self):
        self.assertEqual(normalize(""), "")


class StandardizeIsoTest(TestCase):

    def test_cases(self):
        cases = {
            "": "",
            "2026-09-08": "2026-09-08",                        # date only: unchanged
            "2026-09-08T10:30": "2026-09-08T10:30:00",         # no seconds: ":00" appended
            "2026-09-08T10:30:15": "2026-09-08T10:30:15",
            "2026-09-08T10:30:15+02:00": "2026-09-08T10:30:15",  # truncated to 19 chars
            "  2026-09-08T10:30  ": "2026-09-08T10:30:00",     # surrounding whitespace
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(standardize_iso(raw), expected)

    def test_scraper_has_its_own_copy_and_both_agree(self):
        # DatesMdScraper._standardize_iso duplicates this function. Until
        # one is removed, this keeps the two from drifting apart.
        from events.scrapers.dates_md_scraper import DatesMdScraper

        for raw in ["", "2026-09-08", "2026-09-08T10:30", "2026-09-08T10:30:15+02:00"]:
            with self.subTest(raw=raw):
                self.assertEqual(standardize_iso(raw), DatesMdScraper._standardize_iso(raw))


class ParseTimeRangeTest(TestCase):

    def test_cases(self):
        cases = {
            "10:00 - 12:30": ("10:00", "12:30"),
            "10.00 bis 12.30 Uhr": ("10:00", "12:30"),   # dot separator
            "19:00–21:00": ("19:00", "21:00"),       # en dash, no spaces
            "ab 20:15 Uhr": ("20:15", None),               # single time
            "930": ("09:30", None),                        # bare digits, zero-padded
            "9:05": ("09:05", None),                       # single-digit hour
            "": (None, None),
            None: (None, None),
            "ganztägig": (None, None),                     # no time in the text
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(parse_time_range(raw), expected)
