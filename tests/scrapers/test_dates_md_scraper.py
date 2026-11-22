"""
Test suite for DatesMdScraper.scrape_events and its parsing helpers.

Fixtures live in tests/fixtures/dates_md/. Two groups:
  - listing.html, listing_2026-09-08_page{1,2}.html: real dates-md HTML
    (page1/page2 for 2026-09-08 are byte-identical exports from the live
    site -- kept as-is because that duplication is itself a real edge
    case, see DatesMdPaginationTest.test_identical_content_on_two_pages).
  - everything else: minimal handcrafted HTML that isolates one behaviour
    (pagination markup, date window, missing fields, ...). Built from the
    same structural patterns (ld+json event blocks, a.next / paginatorstatic
    pagination, span.eventoccs, p.cats, link[rel=canonical]) verified
    against the real exports.

A few tests are marked KNOWN BUG: they assert the scraper's *current*
(wrong) behaviour so the suite stays green, the same way the original
dummy test pinned the "should be at 11:00" issue. Search "KNOWN BUG" to
find them; each has a comment explaining what's wrong and why.
"""
from unittest import TestCase, mock
import json
import responses
import datetime
from pathlib import Path

from events.scrapers.dates_md_scraper import DatesMdScraper
from events.scraper_interface import ScraperConfig
from events.util import dedup_exact_url

script_dir = Path(__file__).parent.parent
fixtures_dir = script_dir / "fixtures" / "dates_md"
BASE_LISTING = "https://www.dates-md.de/search/event/veranstaltungen-magdeburg/"


def date_with_tz(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s).replace(tzinfo=datetime.timezone.utc)


def config(after: str, until: str) -> ScraperConfig:
    # A bare "YYYY-MM-DD" `until` means "through the end of that day" (the
    # occurrence-time fix means scrape_until is now an exact instant, not
    # a date the scraper truncates to midnight internally) -- pass a full
    # "...THH:MM:SS" string instead when a test wants an exact boundary.
    if "T" not in until:
        until += "T23:59:59"
    return ScraperConfig(scraper_after=date_with_tz(after), scrape_until=date_with_tz(until))


def listing_url(after: str, until: str, page: int = 1) -> str:
    a, u = after[:10], until[:10]
    return f"{BASE_LISTING}?search_date={a}&search_date_end={u}&page={page}"


def load(name: str) -> str:
    return (fixtures_dir / name).read_text()


def inline_listing(*stubs: dict, next_page: bool = False) -> str:
    """A listing page built from the given ld+json Event stubs, for edge
    cases too small to deserve their own fixture file."""
    blocks = "".join(
        f'<script type="application/ld+json">{json.dumps({"@type": "Event", **stub})}</script>'
        for stub in stubs
    )
    nav = (
        '<a rel="next" class="next" href="?page=2">Nächste</a>'
        if next_page
        else '<a class="next hidden">Nächste</a>'
    )
    return f"<!doctype html><html><body>{blocks}{nav}</body></html>"


class _NoSleepTestCase(TestCase):
    """
    Base class that removes the real DELAY_SECONDS / retry-backoff pauses
    (events.scrapers.dates_md_scraper.time.sleep and events.util.time.sleep
    are separate module-level `time` imports, both real sleeps otherwise)
    so a multi-page or check_details_pages=True test doesn't cost seconds
    of wall-clock time for nothing.
    """

    def setUp(self):
        for target in ("events.scrapers.dates_md_scraper.time.sleep", "events.util.time.sleep"):
            patcher = mock.patch(target, return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)


# ---------------------------------------------------------------------------
# parse_listing_page / has_next_page -- pure parsing, no HTTP involved
# ---------------------------------------------------------------------------
class DatesMdListingParsingTest(TestCase):

    def setUp(self):
        self.scraper = DatesMdScraper()

    def test_parse_listing_real_page(self):
        stubs, has_next = self.scraper.parse_listing_page(load("listing.html"))
        self.assertTrue(has_next)
        self.assertEqual(len(stubs), 20)
        for stub in stubs:
            self.assertIn("description", stub)
            self.assertIn("startDate", stub)
            self.assertIn("endDate", stub)
            self.assertIn("url", stub)
            self.assertIn("eventStatus", stub)
            self.assertIn("name", stub)
            self.assertIn("image", stub)
            self.assertIn("location", stub)
        self.assertEqual(stubs[0]["startDate"], "2026-07-28T11:00:00")
        self.assertEqual(stubs[0]["endDate"], "2026-07-28T17:00:00")
        self.assertEqual(
            stubs[0]["name"],
            "Thomas Bachler - Am Fluss & Sonnenblumen (Fotografie, Druckgrafik)",
        )

    def test_next_link_visible_with_rel_next(self):
        _, has_next = self.scraper.parse_listing_page(load("pagination_page1.html"))
        self.assertTrue(has_next)

    def test_next_link_hidden_means_no_next_page(self):
        # <a class="next hidden"> only (no rel="next") -> last page.
        _, has_next = self.scraper.parse_listing_page(load("pagination_page2.html"))
        self.assertFalse(has_next)

    def test_no_pagination_markup_means_no_next_page(self):
        _, has_next = self.scraper.parse_listing_page(load("no_next_markup.html"))
        self.assertFalse(has_next)

    def test_has_next_via_paginatorstatic_fallback_selector(self):
        # Real markup carries the a.next[rel=next] link; this covers the
        # documented fallback selector (div.paginatorstatic a.next) for
        # pages that only expose that one.
        _, has_next = self.scraper.parse_listing_page(load("next_via_paginatorstatic.html"))
        self.assertTrue(has_next)

    def test_empty_listing_has_zero_stubs(self):
        stubs, _ = self.scraper.parse_listing_page(load("empty_listing.html"))
        self.assertEqual(stubs, [])

    def test_malformed_json_ld_block_is_skipped_not_fatal(self):
        # pagination_page1.html also carries one invalid-JSON script and
        # one valid-but-non-Event script alongside the real "Event 1"
        # stub -- both of the next two tests read that same page.
        stubs, _ = self.scraper.parse_listing_page(load("pagination_page1.html"))
        self.assertEqual(len(stubs), 1)
        self.assertEqual(stubs[0]["name"], "Event 1")

    def test_non_event_ld_json_types_are_ignored(self):
        # Same page: a BreadcrumbList block sits next to the real Event block.
        stubs, _ = self.scraper.parse_listing_page(load("pagination_page1.html"))
        self.assertEqual(len(stubs), 1)
        self.assertEqual(stubs[0]["name"], "Event 1")


# ---------------------------------------------------------------------------
# parse_detail_page -- pure parsing, no HTTP involved
# ---------------------------------------------------------------------------
class DatesMdDetailParsingTest(TestCase):

    def setUp(self):
        self.scraper = DatesMdScraper()
        self.detail = self.scraper.parse_detail_page(load("detail_full.html"))

    def test_picks_the_ld_json_block_with_event_schedule_keywords_or_pricerange(self):
        self.assertEqual(self.detail["name"], "Python Conference 2026")
        self.assertEqual(self.detail["keywords"], "python, conference, tech")
        self.assertEqual(self.detail["priceRange"], "49.99")

    def test_all_occurrences_extracted_with_time_of_day(self):
        self.assertEqual(
            self.detail["_all_occurrences"],
            ["2026-06-20T09:00:00", "2026-06-21T09:00:00", "2026-06-22T09:00:00"],
        )

    def test_category_extracted(self):
        self.assertEqual(self.detail["_category"], "Konferenz")

    def test_venue_website_extracted(self):
        self.assertEqual(self.detail["_venue_website"], "https://pyconf-magdeburg.de")

    def test_canonical_url_extracted(self):
        self.assertEqual(self.detail["_canonical_url"], "https://www.dates-md.de/events/python-conf/")

    def test_missing_canonical_link_yields_empty_string(self):
        html = "<html><head></head><body>%s</body></html>" % (
            '<script type="application/ld+json">{"@type": "Event", "keywords": "x"}</script>'
        )
        detail = self.scraper.parse_detail_page(html)
        self.assertEqual(detail["_canonical_url"], "")

    def test_malformed_ld_json_block_is_skipped_and_the_next_valid_one_is_used(self):
        html = (
            "<html><body>"
            '<script type="application/ld+json">{oops</script>'
            '<script type="application/ld+json"></script>'
            '<script type="application/ld+json">{"@type": "Event", "keywords": "a, b"}</script>'
            "</body></html>"
        )
        detail = self.scraper.parse_detail_page(html)
        self.assertEqual(detail["keywords"], "a, b")


# ---------------------------------------------------------------------------
# scrape_events: date window (scraper_after / scrape_until)
# ---------------------------------------------------------------------------
class DatesMdDateWindowTest(_NoSleepTestCase):

    @responses.activate
    def test_events_outside_the_window_on_either_side_are_excluded(self):
        # date_window.html has one event before scraper_after, one inside,
        # one after scrape_until. Only "Valid Event" should survive.
        responses.get(listing_url("2026-09-05", "2026-09-15"), body=load("date_window.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-05", "2026-09-15"))
        names = [e.event_name for e in events]
        self.assertEqual(names, ["Valid Event"])
        for e in events:
            self.assertGreaterEqual(e.start_iso, date_with_tz("2026-09-05"))
            self.assertLessEqual(e.start_iso, date_with_tz("2026-09-15"))

    @responses.activate
    def test_occurrence_exactly_on_scrape_until_boundary_is_included(self):
        # code uses `if occ_dt > config.scrape_until: skip` -> equal passes.
        # Reuses pagination_page1.html's "Event 1" (2026-09-08T10:00) with
        # scrape_until pinned to that exact timestamp.
        responses.get(listing_url("2026-09-08", "2026-09-08"), body=load("pagination_page1.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-08T10:00:00", "2026-09-08T10:00:00"))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_name, "Event 1")

    @responses.activate
    def test_occurrence_exactly_on_scraper_after_boundary_is_included(self):
        # symmetric case: `if occ_dt < config.scraper_after: skip` -> equal passes.
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=load("pagination_page1.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-08T10:00:00", "2026-09-09T00:00:00"))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_name, "Event 1")


# ---------------------------------------------------------------------------
# scrape_events: pagination
# ---------------------------------------------------------------------------
class DatesMdPaginationTest(_NoSleepTestCase):

    @responses.activate
    def test_two_pages_are_both_fetched_and_combined(self):
        responses.get(listing_url("2026-09-08", "2026-09-09", 1), body=load("pagination_page1.html"))
        responses.get(listing_url("2026-09-08", "2026-09-09", 2), body=load("pagination_page2.html"))
        scraper = DatesMdScraper(max_pages=5)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 2)
        self.assertEqual({e.event_name for e in events}, {"Event 1", "Event 2"})
        self.assertEqual(len(responses.calls), 2)

    @responses.activate
    def test_stops_when_a_page_has_no_next_link(self):
        responses.get(listing_url("2026-09-08", "2026-09-09", 1), body=load("pagination_page1.html"))
        responses.get(listing_url("2026-09-08", "2026-09-09", 2), body=load("pagination_page2.html"))
        scraper = DatesMdScraper(max_pages=5)
        scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        # page2's has_next is False -> no page=3 request should exist.
        requested = {c.request.url for c in responses.calls}
        self.assertTrue(all("page=3" not in u for u in requested))

    @responses.activate
    def test_identical_content_on_two_pages_deduped_not_doubled(self):
        # Real-world capture: page=1 and page=2 for 2026-09-08 came back
        # byte-identical (20 events each, same URLs) -- the site can echo
        # the last real page for an out-of-range page number. seen_urls
        # must still collapse this to 20, not 40.
        responses.get(
            listing_url("2026-09-08", "2026-09-09", 1),
            body=load("listing_2026-09-08_page1.html"),
        )
        responses.get(
            listing_url("2026-09-08", "2026-09-09", 2),
            body=load("listing_2026-09-08_page2.html"),
        )
        scraper = DatesMdScraper(max_pages=2)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        urls = [e.source_url[0] for e in events]
        self.assertEqual(len(urls), len(set(urls)), "duplicate events were not deduped across pages")
        self.assertEqual(len(events), 20)

    @responses.activate
    def test_max_pages_caps_a_pagination_loop(self):
        # Every page in this fixture set claims has_next=True -- a
        # pathological / broken-pagination site. max_pages must stop the
        # crawl instead of looping until MAX_DETAIL_ERR or forever.
        for i in range(1, 4):
            responses.get(listing_url("2026-09-08", "2026-09-09", i), body=load(f"loop_page{i}.html"))
        scraper = DatesMdScraper(max_pages=3)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 3)
        self.assertEqual(len(responses.calls), 3)

    @responses.activate
    def test_listing_fetch_failure_stops_pagination_without_crashing(self):
        responses.add(
            responses.GET,
            listing_url("2026-09-08", "2026-09-09", 1),
            status=500,
        )
        scraper = DatesMdScraper(max_pages=5)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(events, [])

    @mock.patch("events.util.time.sleep", return_value=None)
    @responses.activate
    def test_transient_503_is_retried_then_succeeds(self, _mock_sleep):
        url = listing_url("2026-09-08", "2026-09-09", 1)
        responses.add(responses.GET, url, status=503)
        responses.add(responses.GET, url, body=load("pagination_page2.html"), status=200)
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_name, "Event 2")


# ---------------------------------------------------------------------------
# scrape_events: field extraction
# ---------------------------------------------------------------------------
class DatesMdFieldExtractionTest(_NoSleepTestCase):

    @responses.activate
    def test_listing_only_field_mapping(self):
        # check_details_pages=False: fields come straight from the listing
        # stub. No "keywords" or "priceRange" key exists on a bare stub
        # (verified against the real page1/page2 exports) so those fall
        # back to [] / None.
        responses.get(listing_url("2026-06-01", "2026-06-30"), body=load("listing_for_detail_full.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-06-01", "2026-06-30"))
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.event_name, "Python Conference 2026 (short)")
        self.assertEqual(event.source, ["dates-md"])
        self.assertEqual(event.source_url, ["https://www.dates-md.de/events/python-conf/"])
        self.assertEqual(event.venue_name, "Wrong Listing Venue")
        self.assertIn("Teststr. 1", event.address)
        self.assertEqual(event.keywords, [])
        self.assertIsNone(event.price)
        self.assertEqual(event.image_url, ["https://www.dates-md.de/img.jpg"])

    @responses.activate
    def test_detail_page_field_mapping(self):
        # check_details_pages=True: detail-page data (name, description,
        # venue, price, keywords) overrides the listing stub.
        responses.get(listing_url("2026-06-01", "2026-06-30"), body=load("listing_for_detail_full.html"))
        responses.get(
            "https://www.dates-md.de/events/python-conf/",
            body=load("detail_full.html"),
        )
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-06-01", "2026-06-30"))
        # detail_full.html carries 3 occurrences (20/21/22 June); check the
        # fields on the one this test's mocked detail URL corresponds to.
        self.assertEqual(len(events), 3)
        event = next(e for e in events if e.start_iso.day == 20)
        self.assertEqual(event.event_name, "Python Conference 2026")
        self.assertEqual(event.source, ["dates-md"])
        self.assertEqual(event.source_url, ["https://www.dates-md.de/events/python-conf/"])
        self.assertIn("Python", event.description)
        self.assertEqual(event.venue_name, "Congress Center")
        self.assertIn("Main Street 123", event.address)
        self.assertEqual(event.price, "49.99")
        self.assertIn("image.jpg", event.image_url[0])
        # schema.org keywords is a comma-separated STRING, not a list;
        # extraction splits it into atomic terms (stripped, no empties).
        self.assertEqual(event.keywords, ["python", "conference", "tech"])

    @responses.activate
    def test_occ_dtstart_query_param_is_stripped_from_source_url(self):
        responses.get(listing_url("2026-06-01", "2026-06-30"), body=load("listing_for_detail_full.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-06-01", "2026-06-30"))
        self.assertEqual(events[0].source_url, ["https://www.dates-md.de/events/python-conf/"])

    @responses.activate
    def test_null_image_in_stub_becomes_empty_list_not_none_element(self):
        # Real fixture: "Bilderbuchkino..." stub has "image": null.
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=load("listing_2026-09-08_page1.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        by_name = {e.event_name: e for e in events}
        target = by_name["Bilderbuchkino in der Fahrbibliothek - Hedwig will hoch hinaus"]
        self.assertEqual(target.image_url, [])

    @responses.activate
    def test_missing_optional_fields_do_not_crash_and_default_sensibly(self):
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=load("missing_fields.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(event.venue_name, "")
        self.assertEqual(event.address, "")
        self.assertIsNone(event.geo_lat)
        self.assertIsNone(event.geo_lon)
        self.assertEqual(event.image_url, [])
        self.assertIsNone(event.price)

    @responses.activate
    def test_start_time_hours_minutes_preserved_without_detail_page(self):
        # check_details_pages=False: the fallback occurrence now keeps the
        # full startDate string, not just its date portion.
        with open(fixtures_dir / "listing.html") as f:
            listing_html = f.read()
        scraper = DatesMdScraper(max_pages=1)
        responses.get(
            f"{BASE_LISTING}?search_date=2026-07-28&search_date_end=2026-07-28&page=1",
            body=listing_html,
        )
        cfg = config("2026-07-28T00:00:00", "2026-07-28T23:59:59")
        events = scraper.scrape_events(cfg)
        last_event = events[-1]
        self.assertEqual(last_event.event_name, "Arezo Tajik - Mein Weg in Linien")
        # Real fixture stub startDate is 08:00 (the original dummy test's
        # "should be at 11:00" comment assumed the wrong value -- that was
        # stub[0]'s time, not this last stub's).
        self.assertEqual(last_event.start_iso, date_with_tz("2026-07-28T08:00:00"))
        self.assertEqual(last_event.end_iso, date_with_tz("2026-07-28T18:00:00"))

    @responses.activate
    def test_start_time_preserved_from_real_detail_page_occurrences(self):
        # check_details_pages=True: parse_detail_page reads full ISO
        # datetimes with a time-of-day into detail["_all_occurrences"]
        # (see DatesMdDetailParsingTest); scrape_events now carries that
        # HH:MM through into start_iso instead of truncating every
        # occurrence to a date-only day-bucket key.
        responses.get(listing_url("2026-06-01", "2026-06-30"), body=load("listing_for_detail_full.html"))
        responses.get(
            "https://www.dates-md.de/events/python-conf/",
            body=load("detail_full.html"),
        )
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-06-01", "2026-06-30"))
        self.assertEqual(events[0].start_iso, date_with_tz("2026-06-20T09:00:00"))

    @responses.activate
    def test_multi_occurrence_series_yields_one_event_per_occurrence(self):
        # The detail fixture has 3 occurrences (20/21/22 June), all sharing
        # one canonical source_url. dedup_exact_url keys on (url, day) so
        # each date survives instead of the whole series collapsing to its
        # first occurrence (see test_series_id_shared_across_occurrences).
        responses.get(listing_url("2026-06-01", "2026-06-30"), body=load("listing_for_detail_full.html"))
        responses.get(
            "https://www.dates-md.de/events/python-conf/",
            body=load("detail_full.html"),
        )
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-06-01", "2026-06-30"))
        self.assertEqual(len(events), 3)
        self.assertEqual(sorted(e.start_iso.day for e in events), [20, 21, 22])


# ---------------------------------------------------------------------------
# scrape_events / dedup_exact_url: series linking + deduplication
# ---------------------------------------------------------------------------
class DatesMdDedupAndSeriesTest(_NoSleepTestCase):

    @responses.activate
    def test_same_event_twice_on_one_page_collapses_to_one(self):
        # A calendar site can render the same event twice (e.g. a "today"
        # widget plus the main list) with the same canonical slug URL but
        # a different occ_dtstart query. seen_urls must catch this during
        # listing collection, before it ever reaches dedup_exact_url.
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=load("duplicate_on_same_page.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 1)

    @responses.activate
    def test_two_listing_entries_sharing_one_canonical_url_collapse(self):
        # Two listing stubs with genuinely different slug URLs (an old and
        # a new slug for the same page -- a real dates-md pattern) each
        # resolve, via their own detail page's <link rel=canonical>, to
        # the same canonical URL -> seen_canonicals keeps only the first.
        # (Two stubs differing only by occ_dtstart wouldn't reach this
        # path at all post-fix -- they'd already collapse at the listing
        # stage via seen_urls, since that query string is now stripped.)
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=load("listing_canon.html"))
        responses.get(
            "https://www.dates-md.de/events/canon-event-old-slug/",
            body=load("detail_canon_a.html"),
        )
        responses.get(
            "https://www.dates-md.de/events/canon-event-new-slug/",
            body=load("detail_canon_b.html"),
        )
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].source_url, ["https://www.dates-md.de/events/canon-event/"])

    def test_dedup_exact_url_keeps_first_and_drops_repeats(self):
        from events.scraper_interface import Event
        now = date_with_tz("2026-01-01")
        e1 = Event("A", ["dates-md"], ["https://x.com/e"], now, "d", [], now, now,
                    None, None, None, None, None, [], [])
        e2 = Event("A dup", ["dates-md"], ["https://x.com/e?occ=2"], now, "d", [], now, now,
                    None, None, None, None, None, [], [])
        result = dedup_exact_url([e1, e2])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].event_name, "A")

    def test_dedup_exact_url_case_and_trailing_slash_insensitive(self):
        from events.scraper_interface import Event
        now = date_with_tz("2026-01-01")
        e1 = Event("A", ["dates-md"], ["https://x.com/Event/"], now, "d", [], now, now,
                    None, None, None, None, None, [], [])
        e2 = Event("B", ["dates-md"], ["https://X.com/event"], now, "d", [], now, now,
                    None, None, None, None, None, [], [])
        result = dedup_exact_url([e1, e2])
        self.assertEqual(len(result), 1)

    @responses.activate
    def test_series_id_shared_across_occurrences_of_the_same_event(self):
        # All 3 occurrences (dedup_exact_url keys on (url, day), so all 3
        # survive) must carry the same series_id.
        responses.get(listing_url("2026-06-01", "2026-06-30"), body=load("listing_for_detail_full.html"))
        responses.get(
            "https://www.dates-md.de/events/python-conf/",
            body=load("detail_full.html"),
        )
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-06-01", "2026-06-30"))
        self.assertEqual(len(events), 3)
        series_ids = {tuple(e.series_id) for e in events}
        self.assertEqual(len(series_ids), 1)
        self.assertEqual([e.start_iso.day for e in events], [20, 21, 22])

    @responses.activate
    def test_single_occurrence_event_has_no_series_id(self):
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=load("pagination_page1.html"))
        scraper = DatesMdScraper(max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertIsNone(events[0].series_id)


# ---------------------------------------------------------------------------
# scrape_events: error handling around detail-page fetches
# ---------------------------------------------------------------------------
class DatesMdErrorHandlingTest(_NoSleepTestCase):

    @responses.activate
    def test_detail_fetch_failure_falls_back_to_listing_stub(self):
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=load("pagination_page1.html"))
        responses.add(
            responses.GET,
            "https://www.dates-md.de/events/event-1/",
            status=500,
        )
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].event_name, "Event 1")
        self.assertEqual(events[0].venue_name, "Test Venue")  # from the stub, not a detail page

    @responses.activate
    def test_detail_errors_below_the_limit_do_not_abort(self):
        # 3 stubs, all detail fetches fail. MAX_DETAIL_ERR is 10, so this
        # stays under the abort threshold: it must not raise, and every
        # event must still be produced from its listing stub. The abort
        # itself is covered in DatesMdEdgeCaseTest.
        html = "<!doctype html><html><body>" + "".join(
            f'<script type="application/ld+json">{{"@type":"Event","name":"E{i}",'
            f'"startDate":"2026-09-08T1{i}:00:00","endDate":"2026-09-08T1{i}:30:00",'
            f'"url":"https://www.dates-md.de/events/e{i}/"}}</script>'
            for i in range(1, 4)
        ) + '<a class="next hidden">Nächste</a></body></html>'
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=html)
        for i in range(1, 4):
            responses.add(responses.GET, f"https://www.dates-md.de/events/e{i}/", status=500)
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual(len(events), 3)


# ---------------------------------------------------------------------------
# scrape_events: small edge cases built from inline HTML
# ---------------------------------------------------------------------------
class DatesMdEdgeCaseTest(_NoSleepTestCase):

    def _scrape(self, html, *, after="2026-09-08", until="2026-09-09", **scraper_kwargs):
        responses.get(listing_url(after, until), body=html)
        scraper = DatesMdScraper(max_pages=1, **scraper_kwargs)
        return scraper.scrape_events(config(after, until))

    @responses.activate
    def test_stub_without_a_url_is_skipped(self):
        events = self._scrape(
            inline_listing(
                {"name": "No URL", "startDate": "2026-09-08T10:00:00"},
                {"name": "With URL", "startDate": "2026-09-08T11:00:00",
                 "url": "https://www.dates-md.de/events/with-url/"},
            )
        )
        self.assertEqual([e.event_name for e in events], ["With URL"])

    @responses.activate
    def test_http_url_is_upgraded_to_https_and_relative_url_gets_the_base(self):
        events = self._scrape(
            inline_listing(
                {"name": "Plain http", "startDate": "2026-09-08T10:00:00",
                 "url": "http://www.dates-md.de/events/a/"},
                {"name": "Relative", "startDate": "2026-09-08T11:00:00",
                 "url": "/events/b/"},
            )
        )
        urls = {e.event_name: e.source_url for e in events}
        self.assertEqual(urls["Plain http"], ["https://www.dates-md.de/events/a/"])
        self.assertEqual(urls["Relative"], ["https://www.dates-md.de/events/b/"])

    @responses.activate
    def test_empty_follow_up_page_ends_pagination(self):
        stub = {"name": "Only Event", "startDate": "2026-09-08T10:00:00",
                "url": "https://www.dates-md.de/events/only/"}
        responses.get(listing_url("2026-09-08", "2026-09-09", 1), body=inline_listing(stub, next_page=True))
        responses.get(listing_url("2026-09-08", "2026-09-09", 2), body=load("empty_listing.html"))
        scraper = DatesMdScraper(max_pages=5)
        events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        self.assertEqual([e.event_name for e in events], ["Only Event"])
        self.assertEqual(len(responses.calls), 2)  # page 3 is never requested

    @responses.activate
    def test_detail_errors_at_the_limit_abort_remaining_detail_fetches(self):
        stubs = [
            {"name": f"E{i}", "startDate": f"2026-09-08T1{i}:00:00",
             "url": f"https://www.dates-md.de/events/e{i}/"}
            for i in range(1, 4)
        ]
        responses.get(listing_url("2026-09-08", "2026-09-09"), body=inline_listing(*stubs))
        for i in range(1, 4):
            responses.add(responses.GET, f"https://www.dates-md.de/events/e{i}/", status=500)
        with mock.patch("events.scrapers.dates_md_scraper.MAX_DETAIL_ERR", 2):
            scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
            events = scraper.scrape_events(config("2026-09-08", "2026-09-09"))
        requested = [c.request.url for c in responses.calls]
        self.assertNotIn("https://www.dates-md.de/events/e3/", requested)
        # The stub that trips the limit is dropped along with everything
        # after it; only the stub before it survives.
        self.assertEqual([e.event_name for e in events], ["E1"])

    @responses.activate
    def test_keywords_that_are_not_a_string_or_list_become_an_empty_list(self):
        events = self._scrape(
            inline_listing(
                {"name": "Null", "startDate": "2026-09-08T10:00:00", "keywords": None,
                 "url": "https://www.dates-md.de/events/null/"},
                {"name": "List", "startDate": "2026-09-08T11:00:00", "keywords": ["a", "b"],
                 "url": "https://www.dates-md.de/events/list/"},
            )
        )
        kw = {e.event_name: e.keywords for e in events}
        self.assertEqual(kw["Null"], [])
        self.assertEqual(kw["List"], ["a", "b"])

    @responses.activate
    def test_unparseable_dates_are_kept_as_none_not_dropped(self):
        events = self._scrape(
            inline_listing(
                {"name": "Bad start", "startDate": "bald", "endDate": "2026-09-08T12:00:00",
                 "url": "https://www.dates-md.de/events/bad-start/"},
                {"name": "Bad end", "startDate": "2026-09-08T10:00:00", "endDate": "irgendwann",
                 "url": "https://www.dates-md.de/events/bad-end/"},
            )
        )
        by_name = {e.event_name: e for e in events}
        self.assertEqual(len(events), 2)
        self.assertIsNone(by_name["Bad start"].start_iso)
        self.assertIsNotNone(by_name["Bad start"].end_iso)
        self.assertEqual(by_name["Bad end"].start_iso, date_with_tz("2026-09-08T10:00:00"))
        self.assertIsNone(by_name["Bad end"].end_iso)

    @responses.activate
    def test_later_occurrences_past_scrape_until_are_dropped_individually(self):
        # detail_full has occurrences on 20/21/22 June. The earliest is
        # inside the window, so the event itself is kept, but the 22nd is
        # past scrape_until and must not come through.
        responses.get(listing_url("2026-06-01", "2026-06-21"), body=load("listing_for_detail_full.html"))
        responses.get("https://www.dates-md.de/events/python-conf/", body=load("detail_full.html"))
        scraper = DatesMdScraper(check_details_pages=True, max_pages=1)
        events = scraper.scrape_events(config("2026-06-01", "2026-06-21"))
        self.assertEqual(sorted(e.start_iso.day for e in events), [20, 21])
