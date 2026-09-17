import os
import re
import hashlib
import requests
import time, random
import unicodedata
import logging as log
from datetime import datetime, timezone as _tz
from typing import Optional, List
from dataclasses import dataclass, field
from bs4 import BeautifulSoup
from abc import ABC, abstractmethod

from .scraper_interface import Event

_RETRY_ATTEMPTS = 4
_REQUEST_TIMEOUT = 20


def _backoff_sleep(attempt: int) -> float:
    """Sleeps, and returns the actual number of seconds it slept, so
    callers can log the real duration instead of a value that was never
    passed to time.sleep()."""
    base = 30 * (2 ** (attempt - 1))  # 30, 60, 120, 240s
    jitter = random.uniform(0, base * 0.3)
    wait = base + jitter
    log.warning(f"  backing off {wait:.0f}s (attempt {attempt})")
    time.sleep(wait)
    return wait


def fetch(url: str, session) -> str | None:
    """
    HTTP GET with retry/backoff. Returns raw HTML string or None.
    Override if a scraper needs auth headers, sessions, or different
    retry logic.
    """
    for attempt in range(_RETRY_ATTEMPTS):
        try:
            r = session.get(url, timeout=_REQUEST_TIMEOUT)
            if r.status_code == 200:
                r.encoding = "utf-8"
                return r.text
            elif r.status_code in (503, 429, 502, 504):
                wait = _backoff_sleep(attempt)
                log.warning(
                    f"HTTP {r.status_code}: retrying in {wait:.0f}s (attempt {attempt+1}): {url}"
                )
            else:
                log.warning(f"HTTP {r.status_code}: skipping: {url}")
                return None
        except requests.RequestException as e:
            wait = _backoff_sleep(attempt)
            log.warning(f"Request error ({e}): retrying in {wait:.0f}s")
    log.error(f"All {_RETRY_ATTEMPTS} attempts failed for {url}")
    return None


def download_image(url: str, images_dir: str, session) -> str | None:
    """
    Download image from url into images_dir/<hash>.<ext>.
    Skips if already exists. Returns local path or None.
    Override if a scraper needs special auth or different naming.
    """
    if not url:
        return None
    img_hash = hashlib.sha256(url.encode()).hexdigest()[:12]
    ext = os.path.splitext(url.split("?")[0])[-1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg"):
        ext = ".jpg"
    local_path = os.path.join(images_dir, f"{img_hash}{ext}")
    if os.path.exists(local_path):
        return local_path
    try:
        r = session.get(url, timeout=_REQUEST_TIMEOUT, stream=True)
        r.raise_for_status()
        os.makedirs(images_dir, exist_ok=True)
        with open(local_path, "wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)
        return local_path
    except Exception as e:
        log.warning(f"Image download failed ({url}): {e}")
        return None


def normalize(text: str) -> str:
    """
    Lowercase, strip accents, collapse whitespace.
    Use for _name_normalized and dedup/group keys.
    """
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", text).strip().lower()


def standardize_iso(dt_str: str) -> str:
    if not dt_str:
        return ""
    dt_str = dt_str.strip()[:19]
    if len(dt_str) == 10:
        return dt_str
    if len(dt_str) == 16:
        return dt_str + ":00"
    return dt_str


def parse_time_range(time_text: str) -> tuple[str | None, str | None]:
    time_text = (time_text or "").strip()
    matches = re.findall(r"(\d{1,2}[:.:]\d{2}|\d{3,4})", time_text)

    def norm(t: str) -> str:
        t = re.sub(r"[.:]", "", t).zfill(4)
        return f"{t[:2]}:{t[2:]}"

    if len(matches) >= 2:
        return norm(matches[0]), norm(matches[1])
    elif len(matches) == 1:
        return norm(matches[0]), None
    return None, None


def dedup_exact_url(events: List[Event]) -> List[Event]:
    """
    Remove duplicate Event objects that share the same canonical URL AND
    the same calendar day. Keeps the first occurrence. Call this as the
    last step in scrape_events():

        return ScraperInterface._dedup_exact_url(final_events)

    Keying on (url, day) rather than url alone matters for a recurring
    event: every occurrence of a multi-date series shares one canonical
    page URL, so url-only keying collapsed a 3-date series down to its
    first date. Two occurrences on the *same* day and URL (a genuine
    listing-page duplicate) still collapse to one.

    This only catches duplicates produced by a single scraper (e.g. the
    same event appearing on multiple listing pages). Cross-source duplicates
    are handled later by find_and_handle_duplicates().
    """
    seen: set[tuple[str, object]] = set()
    result: list[Event] = []

    for event in events:
        day = event.start_iso.date() if event.start_iso else None
        keys = {
            (url.split("?")[0].rstrip("/").lower(), day)
            for url in event.source_url if url
        }
        # Skip if ALL (url, day) keys have already been seen
        if keys and keys.issubset(seen):
            log.debug(f"_dedup_exact_url: dropping duplicate {event.source_url} ({day})")
            continue

        seen.update(keys)
        result.append(event)

    before, after = len(events), len(result)
    if before != after:
        log.info(
            f"_dedup_exact_url: {before} → {after} events ({before - after} duplicates removed)"
        )
    return result
