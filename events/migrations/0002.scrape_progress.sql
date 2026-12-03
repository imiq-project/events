-- Tracks how far each scraper source has been scraped, independent of
-- whether any events were actually inserted for a given window. Replaces
-- deriving "how far we've scraped" from MAX(events.start_iso), which
-- stalls on an empty date range and conflates progress across sources.
CREATE TABLE scrape_progress (
    source_name TEXT PRIMARY KEY,
    scraped_until TIMESTAMPTZ NOT NULL
);
