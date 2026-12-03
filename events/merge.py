from __future__ import annotations
import logging as log
from typing import List
from .scraper_interface import Event

def _canonical(url: str) -> str:
    """Strip scheme and query-string noise so URLs from different sources
    can match (http:// vs https:// is the same resource)."""
    url = url.split("://", 1)[-1]
    return url.split("?")[0].rstrip("/").lower()


def _prefer(a: str, b: str) -> str:
    """Return the longer / non-empty string. On an exact length tie, pick
    deterministically (alphabetically smallest) so merge_events(a, b)
    and merge_events(b, a) always agree, instead of silently favoring
    whichever side happened to be `base`."""
    if not a:
        return b
    if not b:
        return a
    if len(a) != len(b):
        return a if len(a) > len(b) else b
    return min(a, b)


def _union(a: list | None, b: list | None) -> list:
    """Merge two lists preserving order, removing exact-string duplicates."""
    seen:   set  = set()
    result: list = []
    for item in (a or []) + (b or []):
        key = str(item)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _merge_two(base: Event, other: Event) -> Event:
    """
    Merge `other` into `base`, field by field.

    Rules:
    - List fields        → union (order-stable, no duplicates)
    - Scalar strings     → prefer longer / non-empty; deterministic
                            (alphabetically smallest) on an exact tie,
                            so the result doesn't depend on merge order
    - Dates              → prefer whichever is set; keep base on conflict
    - Coords             → keep whichever side has a complete (lat, lon)
                            pair; if both do, take the pair that sorts
                            first as a tuple (deterministic, same reason
                            as above) -- never mixes lat from one side
                            with lon from the other
    - series_id          → union
    - scraped_at         → take the more recent timestamp
    - id                 → whichever side has it set survives the merge;
                            if both sides have a (database) id set, that
                            means two already-persisted rows collided on the
                            same source URL, which should never happen, so
                            this raises instead of silently picking one.
    """
    if base.id is not None and other.id is not None and base.id != other.id:
        raise ValueError(
            f"cannot merge two events that both have a database id "
            f"({base.id} and {other.id})"
        )

    # geo: compare (lat, lon) as one pair, not lat/lon independently --
    # otherwise a base with only geo_lat set and an other with only geo_lon
    # set (or two differing pairs) can be recombined into a coordinate that
    # matches neither original source. Deterministic on a tie, same reason
    # as _prefer().
    base_geo_complete = base.geo_lat is not None and base.geo_lon is not None
    other_geo_complete = other.geo_lat is not None and other.geo_lon is not None
    if base_geo_complete and other_geo_complete:
        geo_lat, geo_lon = min(
            (base.geo_lat, base.geo_lon), (other.geo_lat, other.geo_lon)
        )
    elif base_geo_complete:
        geo_lat, geo_lon = base.geo_lat, base.geo_lon
    elif other_geo_complete:
        geo_lat, geo_lon = other.geo_lat, other.geo_lon
    else:
        geo_lat = base.geo_lat if base.geo_lat is not None else other.geo_lat
        geo_lon = base.geo_lon if base.geo_lon is not None else other.geo_lon

    return Event(
        id                = base.id if base.id is not None else other.id,
        event_name        = _prefer(base.event_name,  other.event_name),
        source            = _union(base.source,        other.source),
        source_url        = _union(base.source_url,    other.source_url),
        scraped_at        = max(base.scraped_at, other.scraped_at),
        description       = _prefer(base.description,  other.description),
        keywords          = _union(base.keywords,       other.keywords),
        start_iso         = base.start_iso  or other.start_iso,
        end_iso           = base.end_iso    or other.end_iso,
        venue_name        = _prefer(base.venue_name or "", other.venue_name or "") or None,
        address           = _prefer(base.address or "",    other.address or "")    or None,
        geo_lat           = geo_lat,
        geo_lon           = geo_lon,
        price             = _prefer(base.price or "",  other.price or "") or None,
        image_url         = _union(base.image_url,         other.image_url),
        series_id         = _union(base.series_id,         other.series_id),
    )

def merge_events(accumulated: List[Event], new_events: List[Event]) -> List[Event]:
    """
    Merge `new_events` (from the latest scraper) into `accumulated`
    (events already collected from previous scrapers in this run).

    Deduplication key: canonical source URL overlap.
    If two events share at least one canonical URL they are merged into one.

    Args:
        accumulated:  Running list built up across all scrapers so far.
                      Pass [] on the first scraper call.
        new_events:   Output of one scraper's scrape_events() call,
                      already URL-deduped by _dedup_exact_url().

    Returns:
        New accumulated list — always pass this back as `accumulated`
        on the next scraper call.

    Example (in main.py):
        pool: list[Event] = []
        for scraper in SCRAPERS:
            events = scraper.scrape_events(config)
            pool   = merge_events(pool, events)
        # pool now holds merged, URL-deduped events from all scrapers
    """
    # Build URL → index map from the accumulated list
    url_index: dict[str, int] = {}
    for idx, event in enumerate(accumulated):
        for url in event.source_url:
            url_index[_canonical(url)] = idx

    result = list(accumulated)  # copy so we never mutate the input

    for event in new_events:
        canonical_urls = [_canonical(u) for u in event.source_url if u]

        target_idx: int | None = None
        for cu in canonical_urls:
            if cu in url_index:
                target_idx = url_index[cu]
                break

        if target_idx is None:
            # Genuinely new event — append
            target_idx = len(result)
            result.append(event)
        else:
            # Same event seen from another source — merge fields
            result[target_idx] = _merge_two(result[target_idx], event)

        # Register all URLs of this event to the same slot
        for cu in canonical_urls:
            url_index[cu] = target_idx

    before = len(accumulated) + len(new_events)
    after  = len(result)
    log.info(
        f"merge_events: +{len(new_events)} new | "
        f"{len(accumulated)} accumulated → {after} total "
        f"({before - after} merged)"
    )
    return result
