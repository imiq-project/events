from datetime import datetime, timezone
from typing import Optional, List
from psycopg2 import pool
from yoyo import read_migrations
from yoyo import get_backend
from contextlib import contextmanager
from .scraper_interface import Event
import os
import logging

class Database:

    def __init__(
        self, username: str, password: str, host: str, database: str, port: int
    ) -> None:
        self.conninfo = f"postgresql://{username}:{password}@{host}/{database}"
        self.pool = pool.ThreadedConnectionPool(
            minconn=1,
            maxconn=10,
            host=host,
            database=database,
            user=username,
            password=password,
            port=port,
        )

    @contextmanager
    def _get_connection(self):
        conn = self.pool.getconn()
        try:
            yield conn
        finally:
            self.pool.putconn(conn)

    def migrate(self):
        backend = get_backend(self.conninfo)
        script_dir = os.path.dirname(os.path.realpath(__file__))
        migrations_dir = os.path.join(script_dir, "migrations")
        logging.info(f"Applying migrations from {migrations_dir}")
        migrations = read_migrations(migrations_dir)
        with backend.lock():
            backend.apply_migrations(backend.to_apply(migrations))

    def get_latest_date(self) -> Optional[datetime]:
        with self._get_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT MAX(start_iso) FROM events",
                )
                result = cursor.fetchone()
                if result and result[0] is not None:
                    dt = result[0]
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    return dt
            return None

    _EVENT_COLUMNS = (
        "id, event_name, source, source_url, scraped_at, description, keywords, "
        "start_iso, end_iso, venue_name, address, geo_lat, geo_lon, price, "
        "image_url, series_id"
    )

    @staticmethod
    def _row_to_event(row) -> Event:
        (
            id_, event_name, source, source_url, scraped_at, description, keywords,
            start_iso, end_iso, venue_name, address, geo_lat, geo_lon, price,
            image_url, series_id,
        ) = row
        if start_iso is not None and start_iso.tzinfo is None:
            start_iso = start_iso.replace(tzinfo=timezone.utc)
        if end_iso is not None and end_iso.tzinfo is None:
            end_iso = end_iso.replace(tzinfo=timezone.utc)
        return Event(
            id=id_,
            event_name=event_name,
            source=source,
            source_url=source_url,
            scraped_at=scraped_at,
            description=description,
            keywords=keywords,
            start_iso=start_iso,
            end_iso=end_iso,
            venue_name=venue_name,
            address=address,
            geo_lat=geo_lat,
            geo_lon=geo_lon,
            price=price,
            image_url=image_url,
            series_id=series_id,
        )

    def get_all_events(
        self,
        from_date: Optional[datetime] = None,
        to_date: Optional[datetime] = None,
    ) -> List[Event]:
        with self._get_connection() as conn:
            with conn.cursor() as cursor:
                query = f"SELECT {self._EVENT_COLUMNS} FROM events"
                params = {}
                clauses: list[str] = []

                if from_date is not None:
                    clauses.append("start_iso >= %(from_date)s")
                    params["from_date"] = from_date
                if to_date is not None:
                    clauses.append("start_iso <= %(to_date)s")
                    params["to_date"] = to_date
                if clauses:
                    query += " WHERE " + " AND ".join(clauses)

                query += " ORDER BY start_iso ASC NULLS LAST;"
                cursor.execute(query, params)
                rows = cursor.fetchall()

        return [self._row_to_event(row) for row in rows]

    def get_stale_events(
        self, from_date: datetime, scraped_before: datetime, limit: int
    ) -> List[Event]:
        """
        Up to `limit` upcoming events (start_iso >= from_date) last scraped
        before `scraped_before`, oldest-scraped first. Filtering, ordering,
        and the limit all happen in SQL instead of pulling every upcoming
        event into Python just to sort and slice off the first `limit`.
        """
        with self._get_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT {self._EVENT_COLUMNS} FROM events
                    WHERE start_iso >= %(from_date)s
                      AND scraped_at < %(scraped_before)s
                    ORDER BY scraped_at ASC
                    LIMIT %(limit)s;
                    """,
                    {
                        "from_date": from_date,
                        "scraped_before": scraped_before,
                        "limit": limit,
                    },
                )
                rows = cursor.fetchall()

        return [self._row_to_event(row) for row in rows]

    def get_scrape_progress(self, source_name: str) -> Optional[datetime]:
        """How far `source_name` has been scraped up to (its last
        `scrape_until`), or None if it's never been scraped."""
        with self._get_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT scraped_until FROM scrape_progress WHERE source_name = %(source_name)s",
                    {"source_name": source_name},
                )
                result = cursor.fetchone()
        if not result or result[0] is None:
            return None
        dt = result[0]
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    def set_scrape_progress(self, source_name: str, scraped_until: datetime) -> None:
        """Record that `source_name` has now been scraped up to
        `scraped_until`, regardless of how many events that run found --
        an empty window still counts as scraped, so progress doesn't stall
        re-requesting the same date range forever."""
        with self._get_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO scrape_progress (source_name, scraped_until)
                    VALUES (%(source_name)s, %(scraped_until)s)
                    ON CONFLICT (source_name) DO UPDATE SET
                        scraped_until = EXCLUDED.scraped_until
                    """,
                    {"source_name": source_name, "scraped_until": scraped_until},
                )
                conn.commit()


    def upsert_events(self, events: list[Event]):
        """
        Insert events that have no `id` yet; update the existing row (by `id`)
        for events that do. Never deletes.
        """
        with self._get_connection() as conn:
            with conn.cursor() as cursor:
                for e in events:
                    row = {
                        "id": e.id,
                        "event_name": e.event_name,
                        "source": e.source,
                        "source_url": e.source_url,
                        "scraped_at": e.scraped_at,
                        "description": e.description,
                        "keywords": e.keywords,
                        "start_iso": e.start_iso,
                        "end_iso": e.end_iso,
                        "venue_name": e.venue_name,
                        "address": e.address,
                        "geo_lat": e.geo_lat,
                        "geo_lon": e.geo_lon,
                        "price": e.price,
                        "image_url": e.image_url,
                        "series_id": e.series_id,
                    }
                    if e.id is not None:
                        cursor.execute(
                            """
                            UPDATE events SET
                                event_name = %(event_name)s,
                                source = %(source)s,
                                source_url = %(source_url)s,
                                scraped_at = %(scraped_at)s,
                                description = %(description)s,
                                keywords = %(keywords)s,
                                start_iso = %(start_iso)s,
                                end_iso = %(end_iso)s,
                                venue_name = %(venue_name)s,
                                address = %(address)s,
                                geo_lat = %(geo_lat)s,
                                geo_lon = %(geo_lon)s,
                                price = %(price)s,
                                image_url = %(image_url)s,
                                series_id = %(series_id)s
                            WHERE id = %(id)s
                            """,
                            row,
                        )
                    else:
                        cursor.execute(
                            """
                            INSERT INTO events (
                                event_name, source, source_url,
                                scraped_at, description, keywords, start_iso, end_iso,
                                venue_name, address, geo_lat, geo_lon, price,
                                image_url, series_id
                            ) VALUES (
                                %(event_name)s, %(source)s, %(source_url)s,
                                %(scraped_at)s, %(description)s, %(keywords)s, %(start_iso)s, %(end_iso)s,
                                %(venue_name)s, %(address)s, %(geo_lat)s, %(geo_lon)s, %(price)s,
                                %(image_url)s, %(series_id)s
                            )
                            """,
                            row,
                        )
                conn.commit()
