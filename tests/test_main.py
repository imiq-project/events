"""
Tests for events.main.Runner: the three-priority scheduler in check_scrape()
and the run_scrape() / _rescrape_known_events() helpers it calls.

No database or network is involved. The Database is a Mock whose scrape
progress is backed by a plain dict (so a test can call check_scrape()
twice and see state carry over), and the scrapers are small fakes that
record the ScraperConfig they were handed.

Time is frozen at NOW so "today", the lookahead boundary and the
"scraped N hours ago" checks are exact. Expected values are built from
Runner's own constants (BATCH_SIZE, LOOKAHEAD, ...) instead of repeating
the numbers, so changing a default doesn't break these tests.

What each priority means (see check_scrape):
  1. fill ahead   - scrape the next BATCH_SIZE window for a source that
                    hasn't reached NOW + LOOKAHEAD yet
  2. recheck soon - re-scrape events starting within UPCOMING_SOON_WINDOW
                    whose data is older than RECHECK_IF_OLDER_THAN
  3. rescrape old - re-scrape up to RESCRAPE_BATCH_LIMIT events not
                    scraped for STALE_RESCRAPE_AFTER
Each priority returns as soon as it finds work, so a lower one only runs
when every higher one had nothing to do.
"""
import datetime as dt
from unittest import TestCase, mock

from events.main import Runner
from events.scraper_interface import Event, ScraperInterface

NOW = dt.datetime(2026, 9, 10, 15, 30, tzinfo=dt.timezone.utc)
TODAY_MIDNIGHT = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
CAUGHT_UP = NOW + Runner.LOOKAHEAD  # a source whose progress is here needs no fill-ahead

OLD_ENOUGH_TO_RECHECK = NOW - Runner.RECHECK_IF_OLDER_THAN - dt.timedelta(hours=1)
OLD_ENOUGH_TO_RESCRAPE = NOW - Runner.STALE_RESCRAPE_AFTER - dt.timedelta(days=1)


class FrozenDatetime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


def make_event(**overrides) -> Event:
    fields = dict(
        event_name="Test Event",
        source=["fake"],
        source_url=["https://example.com/event"],
        scraped_at=NOW,
        description="A test event.",
        keywords=[],
        start_iso=NOW + dt.timedelta(days=1),
        end_iso=NOW + dt.timedelta(days=1, hours=2),
        venue_name="Venue",
        address="Address 1",
        geo_lat=52.13,
        geo_lon=11.64,
        price=None,
        image_url=[],
        series_id=None,
        id=None,
    )
    fields.update(overrides)
    return Event(**fields)


class FakeScraper(ScraperInterface):
    def __init__(self, name="fake", events=None, error=None):
        self._name = name
        self._events = events or []
        self._error = error
        self.configs = []

    @property
    def source_name(self) -> str:
        return self._name

    def scrape_events(self, config):
        self.configs.append(config)
        if self._error:
            raise self._error
        return list(self._events)


def make_db(progress=None, upcoming=None, stale=None):
    """A Database mock. `progress` is {source_name: scraped_until} and is
    updated by set_scrape_progress, so it behaves like the real table."""
    db = mock.Mock()
    store = dict(progress or {})
    db.progress = store
    db.get_scrape_progress.side_effect = store.get
    db.set_scrape_progress.side_effect = lambda name, until: store.__setitem__(name, until)
    db.get_all_events.return_value = upcoming or []
    db.get_stale_events.return_value = stale or []
    return db


class RunnerTestCase(TestCase):

    def setUp(self):
        patcher = mock.patch("events.main.datetime", FrozenDatetime)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_runner(self, db, *scrapers):
        runner = Runner(db)
        runner.scrapers = list(scrapers)
        return runner

    def upserted(self, db):
        """The list passed to the most recent db.upsert_events call."""
        return db.upsert_events.call_args[0][0]


# ---------------------------------------------------------------------------
# Priority 1: fill ahead
# ---------------------------------------------------------------------------
class FillAheadTest(RunnerTestCase):

    def test_new_source_starts_today_and_scrapes_one_batch(self):
        scraper = FakeScraper()
        db = make_db()
        self.make_runner(db, scraper).check_scrape()
        self.assertEqual(len(scraper.configs), 1)
        self.assertEqual(scraper.configs[0].scraper_after, TODAY_MIDNIGHT)
        self.assertEqual(scraper.configs[0].scrape_until, TODAY_MIDNIGHT + Runner.BATCH_SIZE)

    def test_existing_progress_is_where_the_next_window_starts(self):
        progress = NOW + dt.timedelta(days=30)
        scraper = FakeScraper()
        db = make_db(progress={"fake": progress})
        self.make_runner(db, scraper).check_scrape()
        self.assertEqual(scraper.configs[0].scraper_after, progress)
        self.assertEqual(scraper.configs[0].scrape_until, progress + Runner.BATCH_SIZE)

    def test_progress_is_saved_after_a_successful_scrape(self):
        scraper = FakeScraper(events=[make_event()])
        db = make_db()
        self.make_runner(db, scraper).check_scrape()
        db.set_scrape_progress.assert_called_once_with("fake", TODAY_MIDNIGHT + Runner.BATCH_SIZE)

    def test_progress_advances_even_when_the_window_has_no_events(self):
        # Regression: progress used to be derived from the latest stored
        # event date, so an empty week never advanced it and the same
        # window was requested forever.
        scraper = FakeScraper(events=[])
        db = make_db()
        runner = self.make_runner(db, scraper)
        runner.check_scrape()
        runner.check_scrape()
        self.assertEqual(
            [c.scraper_after for c in scraper.configs],
            [TODAY_MIDNIGHT, TODAY_MIDNIGHT + Runner.BATCH_SIZE],
        )

    def test_failed_scrape_does_not_advance_progress(self):
        scraper = FakeScraper(error=RuntimeError("site exploded"))
        db = make_db()
        self.make_runner(db, scraper).check_scrape()  # must not raise
        db.set_scrape_progress.assert_not_called()
        self.assertEqual(db.progress, {})

    def test_scraped_events_are_written_to_the_database(self):
        event = make_event(event_name="Fresh")
        db = make_db()
        self.make_runner(db, FakeScraper(events=[event])).check_scrape()
        self.assertEqual([e.event_name for e in self.upserted(db)], ["Fresh"])

    def test_sources_are_filled_in_order_one_window_per_call(self):
        # Each call scrapes one window for the first source still behind
        # the lookahead, then returns. The second source only gets its
        # turn once the first has caught up.
        a, b = FakeScraper("a"), FakeScraper("b")
        db = make_db()
        runner = self.make_runner(db, a, b)

        runner.check_scrape()
        runner.check_scrape()
        self.assertEqual((len(a.configs), len(b.configs)), (2, 0))
        self.assertEqual(
            [c.scraper_after for c in a.configs],
            [TODAY_MIDNIGHT, TODAY_MIDNIGHT + Runner.BATCH_SIZE],
        )

    def test_a_caught_up_source_does_not_hide_one_that_is_behind(self):
        # Regression: one shared "latest date" meant a source that was
        # scraped far ahead made every other source look caught up too.
        a, b = FakeScraper("a"), FakeScraper("b")
        db = make_db(progress={"a": CAUGHT_UP})
        self.make_runner(db, a, b).check_scrape()
        self.assertEqual(len(a.configs), 0)
        self.assertEqual(len(b.configs), 1)
        self.assertEqual(b.configs[0].scraper_after, TODAY_MIDNIGHT)

    def test_progress_one_second_short_of_the_lookahead_still_scrapes(self):
        scraper = FakeScraper()
        db = make_db(progress={"fake": CAUGHT_UP - dt.timedelta(seconds=1)})
        self.make_runner(db, scraper).check_scrape()
        self.assertEqual(len(scraper.configs), 1)

    def test_progress_exactly_at_the_lookahead_counts_as_caught_up(self):
        scraper = FakeScraper()
        db = make_db(progress={"fake": CAUGHT_UP})
        self.make_runner(db, scraper).check_scrape()
        self.assertEqual(scraper.configs, [])

    def test_when_fill_ahead_has_work_lower_priorities_are_not_consulted(self):
        db = make_db()
        self.make_runner(db, FakeScraper()).check_scrape()
        db.get_all_events.assert_not_called()
        db.get_stale_events.assert_not_called()

    def test_error_reading_progress_is_contained_and_falls_through(self):
        db = make_db()
        db.get_scrape_progress.side_effect = RuntimeError("db down")
        scraper = FakeScraper()
        with self.assertLogs(level="ERROR") as logs:
            self.make_runner(db, scraper).check_scrape()  # must not raise
        self.assertIn("Priority 1", logs.output[0])
        self.assertEqual(scraper.configs, [])
        db.get_all_events.assert_called_once()  # Priority 2 still got its turn


# ---------------------------------------------------------------------------
# Priority 2: recheck events starting soon
# ---------------------------------------------------------------------------
class RecheckUpcomingTest(RunnerTestCase):
    """Fill-ahead is satisfied in every test here (progress == CAUGHT_UP)."""

    def setUp(self):
        super().setUp()
        self.start = NOW + dt.timedelta(days=1)

    def runner_for(self, db, scraper=None):
        scraper = scraper or FakeScraper()
        db.progress[scraper.source_name] = CAUGHT_UP
        return self.make_runner(db, scraper), scraper

    def test_asks_the_database_for_events_in_the_soon_window(self):
        db = make_db()
        runner, _ = self.runner_for(db)
        runner.check_scrape()
        db.get_all_events.assert_called_once_with(
            from_date=NOW, to_date=NOW + Runner.UPCOMING_SOON_WINDOW
        )

    def test_event_with_old_data_is_rescraped_for_its_own_start_time(self):
        event = make_event(id=1, start_iso=self.start, scraped_at=OLD_ENOUGH_TO_RECHECK)
        db = make_db(upcoming=[event])
        runner, scraper = self.runner_for(db)
        runner.check_scrape()
        self.assertEqual(len(scraper.configs), 1)
        self.assertEqual(scraper.configs[0].scraper_after, self.start)
        self.assertEqual(scraper.configs[0].scrape_until, self.start)

    def test_event_with_fresh_data_is_left_alone(self):
        event = make_event(id=1, start_iso=self.start, scraped_at=NOW - dt.timedelta(hours=1))
        db = make_db(upcoming=[event])
        runner, scraper = self.runner_for(db)
        runner.check_scrape()
        self.assertEqual(scraper.configs, [])
        db.upsert_events.assert_not_called()
        db.get_stale_events.assert_called_once()  # fell through to Priority 3

    def test_data_exactly_at_the_recheck_age_is_not_yet_stale(self):
        event = make_event(id=1, start_iso=self.start, scraped_at=NOW - Runner.RECHECK_IF_OLDER_THAN)
        db = make_db(upcoming=[event])
        runner, scraper = self.runner_for(db)
        runner.check_scrape()
        self.assertEqual(scraper.configs, [])

    def test_only_the_old_events_in_a_mixed_batch_drive_the_rescrape(self):
        old_start = NOW + dt.timedelta(days=1)
        fresh_start = NOW + dt.timedelta(days=2)
        old = make_event(id=1, event_name="Old", start_iso=old_start, scraped_at=OLD_ENOUGH_TO_RECHECK,
                         source_url=["https://example.com/old"])
        fresh = make_event(id=2, event_name="Fresh", start_iso=fresh_start, scraped_at=NOW,
                           source_url=["https://example.com/fresh"])
        db = make_db(upcoming=[old, fresh])
        runner, scraper = self.runner_for(db)
        runner.check_scrape()
        self.assertEqual(scraper.configs[0].scraper_after, old_start)
        self.assertEqual(scraper.configs[0].scrape_until, old_start)  # not stretched to fresh_start

    def test_when_something_is_rechecked_priority_3_is_not_consulted(self):
        event = make_event(id=1, start_iso=self.start, scraped_at=OLD_ENOUGH_TO_RECHECK)
        db = make_db(upcoming=[event])
        runner, _ = self.runner_for(db)
        runner.check_scrape()
        db.get_stale_events.assert_not_called()

    def test_error_loading_upcoming_events_is_contained_and_falls_through(self):
        db = make_db()
        db.get_all_events.side_effect = RuntimeError("db down")
        runner, _ = self.runner_for(db)
        with self.assertLogs(level="ERROR") as logs:
            runner.check_scrape()  # must not raise
        self.assertIn("Priority 2", logs.output[0])
        db.get_stale_events.assert_called_once()  # Priority 3 still got its turn


# ---------------------------------------------------------------------------
# Priority 3: rescrape events that haven't been scraped for a long time
# ---------------------------------------------------------------------------
class RescrapeStaleTest(RunnerTestCase):

    def runner_for(self, db, scraper=None):
        scraper = scraper or FakeScraper()
        db.progress[scraper.source_name] = CAUGHT_UP
        return self.make_runner(db, scraper), scraper

    def test_asks_the_database_for_old_events_with_the_configured_cutoff_and_limit(self):
        db = make_db()
        runner, _ = self.runner_for(db)
        runner.check_scrape()
        db.get_stale_events.assert_called_once_with(
            from_date=NOW,
            scraped_before=NOW - Runner.STALE_RESCRAPE_AFTER,
            limit=Runner.RESCRAPE_BATCH_LIMIT,
        )

    def test_batch_is_rescraped_over_the_span_of_its_start_times(self):
        first = make_event(id=1, start_iso=NOW + dt.timedelta(days=40), scraped_at=OLD_ENOUGH_TO_RESCRAPE,
                           source_url=["https://example.com/1"])
        last = make_event(id=2, start_iso=NOW + dt.timedelta(days=50), scraped_at=OLD_ENOUGH_TO_RESCRAPE,
                          source_url=["https://example.com/2"])
        db = make_db(stale=[last, first])  # deliberately out of order
        runner, scraper = self.runner_for(db)
        runner.check_scrape()
        self.assertEqual(scraper.configs[0].scraper_after, first.start_iso)
        self.assertEqual(scraper.configs[0].scrape_until, last.start_iso)
        db.upsert_events.assert_called_once()

    def test_nothing_to_do_makes_no_scrape_and_no_write(self):
        db = make_db()
        runner, scraper = self.runner_for(db)
        with self.assertLogs(level="INFO") as logs:
            runner.check_scrape()
        self.assertEqual(scraper.configs, [])
        db.upsert_events.assert_not_called()
        self.assertTrue(any("nothing to do" in line for line in logs.output))

    def test_error_loading_stale_events_is_contained(self):
        db = make_db()
        db.get_stale_events.side_effect = RuntimeError("db down")
        runner, scraper = self.runner_for(db)
        with self.assertLogs(level="ERROR") as logs:
            runner.check_scrape()  # must not raise
        self.assertIn("Priority 3", logs.output[0])
        self.assertEqual(scraper.configs, [])


# ---------------------------------------------------------------------------
# _rescrape_known_events: shared by priorities 2 and 3
# ---------------------------------------------------------------------------
class RescrapeKnownEventsTest(RunnerTestCase):

    def setUp(self):
        super().setUp()
        self.url = "https://example.com/e"
        self.stored = make_event(
            id=7,
            event_name="Concert",
            description="short",
            source_url=[self.url],
            scraped_at=OLD_ENOUGH_TO_RECHECK,
        )

    def rescrape(self, stored, fresh=None, error=None, db=None):
        db = db or make_db()
        scraper = FakeScraper(events=fresh, error=error)
        runner = self.make_runner(db, scraper)
        runner._rescrape_known_events(stored)
        return db, scraper

    def test_fresh_data_is_written_onto_the_same_database_row(self):
        fresh = make_event(
            id=None,
            event_name="Concert (updated title)",
            description="a much longer and more up to date description",
            source_url=[self.url],
            scraped_at=NOW,
        )
        db, _ = self.rescrape([self.stored], fresh=[fresh])
        (written,) = self.upserted(db)
        self.assertEqual(written.id, 7)  # same row, not a duplicate insert
        self.assertEqual(written.event_name, "Concert (updated title)")
        self.assertEqual(written.description, "a much longer and more up to date description")
        self.assertEqual(written.scraped_at, NOW)

    def test_known_event_the_scraper_does_not_return_is_kept_unchanged(self):
        other = make_event(id=8, event_name="Other", source_url=["https://example.com/other"],
                           scraped_at=OLD_ENOUGH_TO_RECHECK)
        fresh = make_event(id=None, source_url=[self.url], scraped_at=NOW)
        db, _ = self.rescrape([self.stored, other], fresh=[fresh])
        by_id = {e.id: e for e in self.upserted(db)}
        self.assertEqual(set(by_id), {7, 8})
        self.assertEqual(by_id[8].event_name, "Other")
        self.assertEqual(by_id[8].scraped_at, OLD_ENOUGH_TO_RECHECK)

    def test_scraper_failure_does_not_wipe_or_alter_stored_events(self):
        with self.assertLogs(level="ERROR"):
            db, _ = self.rescrape([self.stored], error=RuntimeError("site down"))
        (written,) = self.upserted(db)
        self.assertEqual(written.id, 7)
        self.assertEqual(written.event_name, "Concert")
        self.assertEqual(written.scraped_at, OLD_ENOUGH_TO_RECHECK)

    def test_events_without_a_start_time_are_skipped_entirely(self):
        undated = make_event(id=9, start_iso=None, scraped_at=OLD_ENOUGH_TO_RECHECK)
        with self.assertLogs(level="WARNING"):
            db, scraper = self.rescrape([undated])
        self.assertEqual(scraper.configs, [])
        db.upsert_events.assert_not_called()

    def test_database_write_failure_is_contained(self):
        db = make_db()
        db.upsert_events.side_effect = RuntimeError("write failed")
        with self.assertLogs(level="ERROR") as logs:
            self.rescrape([self.stored], fresh=[make_event(source_url=[self.url])], db=db)
        self.assertIn("DB write failed", logs.output[0])


# ---------------------------------------------------------------------------
# run_scrape
# ---------------------------------------------------------------------------
class RunScrapeTest(RunnerTestCase):

    window = None

    def setUp(self):
        super().setUp()
        from events.scraper_interface import ScraperConfig
        self.window = ScraperConfig(scraper_after=TODAY_MIDNIGHT, scrape_until=TODAY_MIDNIGHT + Runner.BATCH_SIZE)

    def test_events_for_the_same_url_from_two_sources_are_merged_into_one(self):
        a = FakeScraper("a", events=[make_event(source=["a"], source_url=["https://example.com/same"])])
        b = FakeScraper("b", events=[make_event(source=["b"], source_url=["https://example.com/same"])])
        db = make_db()
        self.make_runner(db, a, b).run_scrape(self.window)
        (merged,) = self.upserted(db)
        self.assertEqual(sorted(merged.source), ["a", "b"])

    def test_defaults_to_every_registered_scraper(self):
        a, b = FakeScraper("a"), FakeScraper("b")
        db = make_db()
        self.make_runner(db, a, b).run_scrape(self.window)
        self.assertEqual((len(a.configs), len(b.configs)), (1, 1))

    def test_explicit_scraper_list_limits_the_run(self):
        a, b = FakeScraper("a"), FakeScraper("b")
        db = make_db()
        self.make_runner(db, a, b).run_scrape(self.window, scrapers=[b])
        self.assertEqual((len(a.configs), len(b.configs)), (0, 1))

    def test_one_failing_scraper_does_not_stop_the_others_or_advance_its_own_progress(self):
        bad = FakeScraper("bad", error=RuntimeError("boom"))
        good = FakeScraper("good", events=[make_event(event_name="From good")])
        db = make_db()
        with self.assertLogs(level="ERROR"):
            self.make_runner(db, bad, good).run_scrape(self.window)
        self.assertEqual(set(db.progress), {"good"})
        self.assertEqual([e.event_name for e in self.upserted(db)], ["From good"])

    def test_database_write_failure_is_contained(self):
        db = make_db()
        db.upsert_events.side_effect = RuntimeError("write failed")
        with self.assertLogs(level="ERROR") as logs:
            self.make_runner(db, FakeScraper(events=[make_event()])).run_scrape(self.window)
        self.assertIn("DB write failed", logs.output[0])
