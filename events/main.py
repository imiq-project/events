from .scraper_interface import ScraperInterface, Event, ScraperConfig
from .merge import merge_events
from .scrapers.dates_md_scraper import DatesMdScraper
from threading import Thread
import os

import schedule
from datetime import datetime, timezone, timedelta
import logging as log
import time
from .db import Database
from .api import app


class Runner:

    BATCH_SIZE = timedelta(days=7)
    LOOKAHEAD = timedelta(days=int(os.environ.get("LOOKAHEAD_DAYS", 365)))

    # Priority 2: how soon an event has to start to be worth rechecking, and
    # how long ago it must have last been scraped before it's worth the request.
    UPCOMING_SOON_WINDOW = timedelta(days=int(os.environ.get("UPCOMING_SOON_DAYS", 3)))
    RECHECK_IF_OLDER_THAN = timedelta(hours=int(os.environ.get("RECHECK_HOURS", 12)))

    # Priority 3: how long ago an event must have last been scraped before it's worth the request.
    STALE_RESCRAPE_AFTER = timedelta(days=int(os.environ.get("STALE_RESCRAPE_AFTER", 30)))
    RESCRAPE_BATCH_LIMIT = int(os.environ.get("RESCRAPE_BATCH_LIMIT", 50))

    def __init__(self, db: Database) -> None:
        self.scrapers: list[ScraperInterface] = [
            DatesMdScraper(),
        ]
        self.db = db

    def check_scrape(self):
        now = datetime.now(timezone.utc)

        # Priority 1: fill each source up to the lookahead, independently.
        # Progress is tracked per source_name (scrape_progress table) and
        # advances after every attempted window, whether or not it found
        # any events -- an empty week still counts as scraped, so this
        # doesn't stall re-requesting the same range forever, and one
        # source being caught up doesn't hide another source that isn't.
        try:
            for scraper in self.scrapers:
                progress = self.db.get_scrape_progress(scraper.source_name)
                start_date = progress or now.replace(hour=0, minute=0, second=0, microsecond=0)
                if start_date < now + self.LOOKAHEAD:
                    end_date = start_date + self.BATCH_SIZE
                    config = ScraperConfig(scraper_after=start_date, scrape_until=end_date)
                    log.info(
                        f"Scraping {scraper.source_name} to fill ahead: {start_date} till {end_date}"
                    )
                    self.run_scrape(config, scrapers=[scraper])
                    return
        except Exception as e:
            log.error(f"Priority 1 (fill ahead) failed: {e}", exc_info=True)

        # Priority 2: check correctness of events upcoming soon
        try:
            upcoming = self.db.get_all_events(
                from_date=now,
                to_date=now + self.UPCOMING_SOON_WINDOW,
            )
            needs_recheck = [
                e for e in upcoming if e.scraped_at < now - self.RECHECK_IF_OLDER_THAN
            ]
            if needs_recheck:
                log.info(
                    f"Re-checking {len(needs_recheck)} of {len(upcoming)} "
                    f"upcoming events (last scraped over "
                    f"{self.RECHECK_IF_OLDER_THAN} ago)"
                )
                self._rescrape_known_events(needs_recheck)
                return
        except Exception as e:
            log.error(f"Priority 2 (recheck upcoming) failed: {e}", exc_info=True)

        # Priority 3: re-scrape events which have been scraped a long time ago
        try:
            stale_cutoff = now - self.STALE_RESCRAPE_AFTER
            batch = self.db.get_stale_events(
                from_date=now, scraped_before=stale_cutoff, limit=self.RESCRAPE_BATCH_LIMIT
            )
            if batch:
                log.info(f"Priority 3: re-scraping {len(batch)} stale events")
                self._rescrape_known_events(batch)
                return
        except Exception as e:
            log.error(f"Priority 3 (rescrape stale) failed: {e}", exc_info=True)

        log.info("check_scrape: nothing to do")

    def run_scrape(self, config: ScraperConfig, scrapers: list[ScraperInterface] | None = None):
        pool: list[Event] = []
        for scraper in scrapers if scrapers is not None else self.scrapers:
            try:
                log.info(
                    f"Scraping {scraper.source_name} until {config.scrape_until}..."
                )
                events = scraper.scrape_events(config)
                log.info(f"{scraper.source_name}: {len(events)} events after URL dedup")
                pool = merge_events(pool, events)
                self.db.set_scrape_progress(scraper.source_name, config.scrape_until)
            except Exception as e:
                log.error(f"{scraper.source_name} failed: {e}", exc_info=True)

        log.info(f"After URL merge: {len(pool)} events")

        # pool = find_and_handle_duplicates(pool)
        # log.info(f"After fuzzy dedup: {len(pool)} events")

        try:
            self.db.upsert_events(pool)
        except Exception as e:
            log.error(f"DB write failed: {e}", exc_info=True)

    def _rescrape_known_events(self, events: list[Event]) -> None:
        """
        Re-scrapes just the date window those events fall in, then reuses
        merge_events() to match the fresh results back to `events` by
        canonical source URL — this is what carries `id` over onto the
        fresh data before it's written back. Events in `events` that no
        scraper returns this time around are left untouched (e.g. a
        transient fetch failure won't wipe them).
        """
        starts = [e.start_iso for e in events if e.start_iso]
        if not starts:
            log.warning("_rescrape_known_events: no events with start_iso, skipping")
            return

        config = ScraperConfig(scraper_after=min(starts), scrape_until=max(starts))

        fresh: list[Event] = []
        for scraper in self.scrapers:
            try:
                fresh = merge_events(fresh, scraper.scrape_events(config))
            except Exception as e:
                log.error(
                    f"{scraper.source_name} failed during re-scrape: {e}",
                    exc_info=True,
                )

        try:
            merged = merge_events(events, fresh)
            self.db.upsert_events(merged)
            log.info(
                f"Re-scrape complete: {len(merged)} events written "
                f"for [{config.scraper_after}, {config.scrape_until}]"
            )
        except Exception as e:
            log.error(f"Re-scrape DB write failed: {e}", exc_info=True)

    def run(self):
        scheduler = schedule.Scheduler()
        self.check_scrape()
        scheduler.every().day.at("03:00").do(self.check_scrape)
        scheduler.every().day.at("22:00").do(self.check_scrape)
        while True:
            scheduler.run_pending()
            time.sleep(60)


if __name__ == "__main__":
    log.basicConfig(
        level="INFO",
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )

    db = Database(
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(os.environ.get("DB_PORT", 5432)),
        username=os.environ.get("DB_USER", "postgres"),
        password=os.environ["DB_PASSWORD"],  # required
        database=os.environ.get("DB_DATABASE", "postgres"),
    )
    db.migrate()

    runner = Runner(db)
    Thread(target=runner.run).start()

    app.db = db
    app.run(host="0.0.0.0", port=3000)
