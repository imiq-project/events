"""
Test suite for events.merge.merge_events / _merge_two.

IMPORTANT about "commutativity": merge_events(a, b) and merge_events(b, a)
produce the same *content* per merged event, but list-valued fields
(source, source_url, keywords, image_url, series_id) are built by
_union() which preserves insertion order -- and which list is "first"
depends on merge order. So Event(**) == Event(**) can be False between
the two calls even though nothing is actually wrong. assert_events_equal
below normalizes list-field order before comparing; use it (not bare
assertEqual on Events) for every commutativity-style check.
"""
from unittest import TestCase
import copy
import datetime

from events.scraper_interface import Event
from events.merge import merge_events, _merge_two, _canonical, _prefer, _union


def dt(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s).replace(tzinfo=datetime.timezone.utc)


def make_event(**overrides) -> Event:
    fields = dict(
        event_name="Test Event",
        source=["source1"],
        source_url=["https://example.com/event"],
        scraped_at=dt("2026-01-01T00:00:00"),
        description="A test event.",
        keywords=[],
        start_iso=dt("2026-06-01T10:00:00"),
        end_iso=dt("2026-06-01T12:00:00"),
        venue_name="Venue",
        address="Address 1",
        geo_lat=52.13,
        geo_lon=11.64,
        price="10.00",
        image_url=["https://example.com/img.jpg"],
        series_id=[],
        id=None,
    )
    fields.update(overrides)
    return Event(**fields)


def assert_events_equal(test: TestCase, a: Event, b: Event):
    """Field-by-field equality where list fields are compared as sets,
    since _union()'s insertion order legitimately depends on merge order."""
    list_fields = {"source", "source_url", "keywords", "image_url", "series_id"}
    for field in a.__dataclass_fields__:
        va, vb = getattr(a, field), getattr(b, field)
        if field in list_fields:
            test.assertEqual(sorted(map(str, va or [])), sorted(map(str, vb or [])), f"field {field!r} differs")
        else:
            test.assertEqual(va, vb, f"field {field!r} differs")


class MergeEventsBasicsTest(TestCase):

    def test_two_empty_lists(self):
        self.assertEqual(merge_events([], []), [])

    def test_one_empty_list_either_side(self):
        e = make_event()
        self.assertEqual(merge_events([e], []), [e])
        self.assertEqual(merge_events([], [e]), [e])

    def test_merging_event_with_itself_is_a_no_op(self):
        e = make_event(source=["s1"], keywords=["a", "b"])
        result = merge_events([e], [e])
        self.assertEqual(len(result), 1)
        assert_events_equal(self, result[0], e)
        # union of a list with itself must not duplicate entries
        self.assertEqual(result[0].source, ["s1"])
        self.assertEqual(result[0].keywords, ["a", "b"])

    def test_merge_events_with_all_entries_equal_returns_equivalent_list(self):
        list_a = [make_event(source_url=["https://x.com/1"]), make_event(source_url=["https://x.com/2"])]
        result = merge_events(list_a, list_a)
        self.assertEqual(len(result), len(list_a))
        for original, merged in zip(list_a, result):
            assert_events_equal(self, original, merged)

    def test_genuinely_new_event_is_appended(self):
        existing = make_event(source_url=["https://x.com/1"])
        new = make_event(source_url=["https://x.com/2"], event_name="New Event")
        result = merge_events([existing], [new])
        self.assertEqual(len(result), 2)

    def test_only_the_matching_event_is_merged_others_are_untouched(self):
        a1 = make_event(source_url=["https://x.com/1"], event_name="A1")
        a2 = make_event(source_url=["https://x.com/2"], event_name="A2")
        b = make_event(source_url=["https://x.com/1"], event_name="A1 longer name from source B", source=["s2"])
        result = merge_events([a1, a2], [b])
        self.assertEqual(len(result), 2)
        self.assertEqual(result[1], a2)  # untouched
        self.assertEqual(result[0].event_name, "A1 longer name from source B")
        self.assertEqual(result[0].source, ["source1", "s2"])

    def test_input_events_are_not_mutated(self):
        # _merge_two must return a new Event, never edit base/other in
        # place -- a future change that starts mutating shared objects
        # instead of returning new ones would corrupt whichever list the
        # caller still holds a reference to.
        a = make_event(
            event_name="Short", source=["s1"], source_url=["https://x.com/1"], keywords=["k1"]
        )
        b = make_event(
            event_name="Much longer name", source=["s2"], source_url=["https://x.com/1"], keywords=["k2"]
        )
        a_before = copy.deepcopy(a)
        b_before = copy.deepcopy(b)

        merge_events([a], [b])

        assert_events_equal(self, a, a_before)
        assert_events_equal(self, b, b_before)


class MergeEventsCommutativityTest(TestCase):

    def test_merge_order_does_not_change_the_result_content(self):
        list_a = [make_event(source_url=["https://x.com/1"], event_name="A")]
        list_b = [make_event(source_url=["https://x.com/1"], event_name="B, but longer than A")]
        result_ab = merge_events(list_a, list_b)
        result_ba = merge_events(list_b, list_a)
        self.assertEqual(len(result_ab), len(result_ba))
        assert_events_equal(self, result_ab[0], result_ba[0])

    def test_longer_title_and_description_win_regardless_of_order(self):
        event_short = make_event(
            event_name="Python Conf",
            description="Short desc.",
            source=["source1"],
            source_url=["https://x.com/py-conf"],
        )
        event_long = make_event(
            event_name="International Python Conference 2026",
            description="A much longer description of the event, with many more details.",
            source=["source2"],
            source_url=["https://x.com/py-conf"],
        )
        result_ab = merge_events([event_short], [event_long])
        result_ba = merge_events([event_long], [event_short])

        self.assertEqual(result_ab[0].event_name, result_ba[0].event_name)
        self.assertEqual(result_ab[0].event_name, "International Python Conference 2026")
        self.assertEqual(len(result_ab[0].description), len(result_ba[0].description))
        self.assertIn("source1", result_ab[0].source)
        self.assertIn("source2", result_ab[0].source)
        self.assertIn("source1", result_ba[0].source)
        self.assertIn("source2", result_ba[0].source)

    def test_tie_length_fields_are_now_order_independent(self):
        # _prefer() breaks an exact-length tie lexicographically instead
        # of always keeping the base side, so merge_events(a, b) and
        # merge_events(b, a) agree even when both fields are equal length.
        event_x = make_event(venue_name="Alpha Hall", source_url=["https://x.com/tie"])
        event_y = make_event(venue_name="Bravo Hall", source_url=["https://x.com/tie"])  # same length as "Alpha Hall"
        result_xy = merge_events([event_x], [event_y])
        result_yx = merge_events([event_y], [event_x])
        self.assertEqual(result_xy[0].venue_name, "Alpha Hall")
        self.assertEqual(result_yx[0].venue_name, "Alpha Hall")
        self.assertEqual(result_xy[0].venue_name, result_yx[0].venue_name)

    def test_geo_coords_pick_a_deterministic_winner(self):
        # When both sides have complete coordinates, _merge_two() picks
        # the lexicographically smaller (lat, lon) pair instead of
        # whichever side happens to be "base", so order no longer matters.
        event_x = make_event(geo_lat=1.0, geo_lon=1.0, source_url=["https://x.com/geo"])
        event_y = make_event(geo_lat=2.0, geo_lon=2.0, source_url=["https://x.com/geo"])
        result_xy = merge_events([event_x], [event_y])
        result_yx = merge_events([event_y], [event_x])
        self.assertEqual(result_xy[0].geo_lat, result_yx[0].geo_lat)
        self.assertEqual(result_xy[0].geo_lat, 1.0)


class MergeEventsIdFieldTest(TestCase):

    def test_id_survives_merge_regardless_of_which_side_has_it(self):
        with_id = make_event(id=42, source=["s1"], source_url=["https://x.com/1"])
        without_id = make_event(id=None, source=["s2"], source_url=["https://x.com/1"])

        result_ab = merge_events([with_id], [without_id])
        result_ba = merge_events([without_id], [with_id])

        self.assertEqual(result_ab[0].id, 42)
        self.assertEqual(result_ba[0].id, 42)

    def test_id_survives_merge_with_a_different_id_value_too(self):
        with_id = make_event(id=7, source_url=["https://x.com/1"])
        without_id = make_event(id=None, source_url=["https://x.com/1"])
        result = merge_events([with_id], [without_id])
        self.assertEqual(result[0].id, 7)

    def test_matching_ids_on_both_sides_merge_without_error(self):
        a = make_event(id=5, source_url=["https://x.com/1"])
        b = make_event(id=5, source_url=["https://x.com/1"])
        result = merge_events([a], [b])
        self.assertEqual(result[0].id, 5)

    def test_conflicting_ids_on_both_sides_raises(self):
        a = make_event(id=5, source_url=["https://x.com/1"])
        b = make_event(id=7, source_url=["https://x.com/1"])
        with self.assertRaises(ValueError):
            merge_events([a], [b])

    def test_conflicting_ids_raises_regardless_of_order(self):
        a = make_event(id=5, source_url=["https://x.com/1"])
        b = make_event(id=7, source_url=["https://x.com/1"])
        with self.assertRaises(ValueError):
            merge_events([b], [a])


class MergeEventsUrlMatchingTest(TestCase):

    def test_query_string_case_and_trailing_slash_are_ignored(self):
        a = make_event(source=["s1"], source_url=["https://X.com/Event/?utm=newsletter"])
        b = make_event(source=["s2"], source_url=["https://x.com/event"])
        result = merge_events([a], [b])
        self.assertEqual(len(result), 1)

    def test_scheme_mismatch_no_longer_prevents_a_match(self):
        # _canonical() strips the scheme before comparing, so the same
        # page reported over http:// and https:// by two sources merges
        # into one event.
        a = make_event(source=["s1"], source_url=["http://example.com/event"])
        b = make_event(source=["s2"], source_url=["https://example.com/event"])
        result = merge_events([a], [b])
        self.assertEqual(len(result), 1)

    def test_empty_source_url_never_matches_and_never_crashes(self):
        a = make_event(source_url=[])
        b = make_event(source_url=[])
        result = merge_events([a], [b])
        self.assertEqual(len(result), 2)

    def test_multi_url_event_bridges_two_previously_unrelated_events(self):
        # A (url1) and C (url2) share nothing directly; B carries both
        # urls and must merge all three into a single event.
        event_a = make_event(event_name="A", source=["srcA"], source_url=["https://x.com/url1"])
        event_b = make_event(
            event_name="B", source=["srcB"], source_url=["https://x.com/url1", "https://x.com/url2"]
        )
        event_c = make_event(event_name="C", source=["srcC"], source_url=["https://x.com/url2"])

        pool = merge_events([], [event_a])
        pool = merge_events(pool, [event_b])
        pool = merge_events(pool, [event_c])

        self.assertEqual(len(pool), 1)
        self.assertEqual(sorted(pool[0].source), ["srcA", "srcB", "srcC"])
        self.assertEqual(sorted(pool[0].source_url), ["https://x.com/url1", "https://x.com/url2"])

    def test_partial_url_overlap_registers_all_urls_for_future_matches(self):
        event_a = make_event(source=["srcA"], source_url=["https://x.com/url1"])
        event_b = make_event(source=["srcB"], source_url=["https://x.com/url1", "https://x.com/url2"])
        pool = merge_events([event_a], [event_b])
        # a third, later event matching only url2 (never seen with A directly)
        event_c = make_event(source=["srcC"], source_url=["https://x.com/url2"])
        pool = merge_events(pool, [event_c])
        self.assertEqual(len(pool), 1)
        self.assertEqual(sorted(pool[0].source), ["srcA", "srcB", "srcC"])


class MergeTwoFieldRulesTest(TestCase):
    """Direct tests of _merge_two()'s per-field rules, base=a, other=b."""

    def test_prefer_longer_nonempty_string(self):
        self.assertEqual(_prefer("short", "a much longer string"), "a much longer string")
        self.assertEqual(_prefer("", "fallback"), "fallback")
        self.assertEqual(_prefer("keep", ""), "keep")
        self.assertEqual(_prefer("", ""), "")

    def test_union_dedups_exact_matches_preserves_order(self):
        self.assertEqual(_union(["a", "b"], ["b", "c"]), ["a", "b", "c"])
        self.assertEqual(_union(None, ["x"]), ["x"])
        self.assertEqual(_union(["x"], None), ["x"])

    def test_image_url_is_wired_to_union_not_just_union_itself(self):
        # Proves image_url actually goes through _union() inside
        # _merge_two -- not just that _union() works in isolation.
        a = make_event(image_url=["https://x.com/a.jpg"])
        b = make_event(image_url=["https://x.com/b.jpg"])
        merged = _merge_two(a, b)
        self.assertEqual(merged.image_url, ["https://x.com/a.jpg", "https://x.com/b.jpg"])

    def test_union_is_literal_string_match_case_sensitive(self):
        # Documents current behaviour: "Jazz" and "jazz" are kept as two
        # separate keywords since _union() keys on str(item) verbatim.
        # Worth normalizing (lower + strip) if that's not intended.
        self.assertEqual(_union(["Jazz"], ["jazz"]), ["Jazz", "jazz"])

    def test_scraped_at_takes_the_more_recent_timestamp(self):
        a = make_event(scraped_at=dt("2026-01-01T00:00:00"), source_url=["https://x.com/1"])
        b = make_event(scraped_at=dt("2026-02-01T00:00:00"), source_url=["https://x.com/1"])
        self.assertEqual(_merge_two(a, b).scraped_at, dt("2026-02-01T00:00:00"))
        self.assertEqual(_merge_two(b, a).scraped_at, dt("2026-02-01T00:00:00"))

    def test_start_and_end_iso_fall_back_to_whichever_side_has_it(self):
        a = make_event(start_iso=None, end_iso=dt("2026-06-01T12:00:00"))
        b = make_event(start_iso=dt("2026-06-01T10:00:00"), end_iso=None)
        merged = _merge_two(a, b)
        self.assertEqual(merged.start_iso, dt("2026-06-01T10:00:00"))
        self.assertEqual(merged.end_iso, dt("2026-06-01T12:00:00"))

    def test_price_prefers_set_value_over_none(self):
        a = make_event(price=None)
        b = make_event(price="19.99")
        self.assertEqual(_merge_two(a, b).price, "19.99")
        self.assertEqual(_merge_two(b, a).price, "19.99")

    def test_geo_only_one_side_has_coordinates_in_either_order(self):
        with_geo = make_event(geo_lat=52.13, geo_lon=11.64)
        without = make_event(geo_lat=None, geo_lon=None)
        for a, b in [(with_geo, without), (without, with_geo)]:
            merged = _merge_two(a, b)
            self.assertEqual((merged.geo_lat, merged.geo_lon), (52.13, 11.64))

    def test_geo_neither_side_has_coordinates(self):
        merged = _merge_two(make_event(geo_lat=None, geo_lon=None), make_event(geo_lat=None, geo_lon=None))
        self.assertEqual((merged.geo_lat, merged.geo_lon), (None, None))

    def test_geo_half_set_on_each_side_is_kept_per_axis(self):
        # Neither side has a complete pair, so there's no pair to prefer;
        # each axis falls back to whichever side has it.
        a = make_event(geo_lat=52.13, geo_lon=None)
        b = make_event(geo_lat=None, geo_lon=11.64)
        merged = _merge_two(a, b)
        self.assertEqual((merged.geo_lat, merged.geo_lon), (52.13, 11.64))

    def test_geo_complete_pair_beats_a_half_set_pair(self):
        # A complete pair must win as a unit, never be recombined with the
        # other side's lone lat.
        complete = make_event(geo_lat=1.0, geo_lon=2.0)
        half = make_event(geo_lat=9.0, geo_lon=None)
        for a, b in [(complete, half), (half, complete)]:
            merged = _merge_two(a, b)
            self.assertEqual((merged.geo_lat, merged.geo_lon), (1.0, 2.0))

    def test_canonical_strips_scheme_query_and_trailing_slash_and_lowercases(self):
        self.assertEqual(_canonical("https://X.com/Event/?utm=abc"), "x.com/event")
        self.assertEqual(_canonical("https://x.com/event"), "x.com/event")
        self.assertEqual(_canonical("http://x.com/event"), "x.com/event")
