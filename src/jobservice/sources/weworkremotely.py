"""We Work Remotely (remote-only job board) via its public RSS feed.

Feed: https://weworkremotely.com/remote-jobs.rss holds the latest ~100 listings of every
category, each with the full description, so no job page is opened: one request per run.
Each item names a region ("Anywhere in the World", "USA Only"...) and often the countries
applicants may live in; the country list is the stricter of the two and wins.
robots.txt (checked 2026-12-21) allows everything except account and admin pages. Owner's
decision 2026-12-22: connect it, although few junior vacancies for Czechia were seen.
"""

import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from email.utils import parsedate_to_datetime

from jobservice import places
from jobservice.http import HttpClient
from jobservice.models import SearchFilter, Vacancy
from jobservice.text import html_to_text

log = logging.getLogger(__name__)

FEED = "https://weworkremotely.com/remote-jobs.rss"
_FLAGS = re.compile("[\U0001f1e6-\U0001f1ff]")  # regional indicator letters of flag emoji
_LIST_SEP = re.compile(r",\s*(?:and\s+)?|\s+and\s+")


def countries(text: str | None) -> list[str]:
    """'🇨🇦 Canada, 🇬🇧 United Kingdom, and 🇺🇸 United States' -> ['Canada', ...]."""
    names = _LIST_SEP.split(_FLAGS.sub("", text or ""))
    return [n.strip() for n in names if n.strip()]


def _iso(date: str | None) -> str | None:
    try:
        return parsedate_to_datetime(date).isoformat() if date else None
    except (TypeError, ValueError):
        return None


def parse_feed(xml: str | bytes) -> list[Vacancy]:
    vacancies = []
    for item in ET.fromstring(xml).iter("item"):
        guid = (item.findtext("guid") or item.findtext("link") or "").strip()
        url = guid.split("?", 1)[0]
        if "/remote-jobs/" not in url:
            continue
        firm, sep, role = (item.findtext("title") or "").partition(":")
        if not sep:
            firm, role = "", firm
        names = countries(item.findtext("country"))
        region = (item.findtext("region") or "").strip()
        location = places.applicant_location(names) or region or None
        description = item.findtext("description") or None
        published = item.findtext("pubDate")
        vacancies.append(
            Vacancy(
                source="weworkremotely",
                external_id=url.rstrip("/").rsplit("/", 1)[-1],
                title=role.strip() or url,
                company=firm.strip() or None,
                url=url,
                description_html=description,
                description_text=html_to_text(description),
                published_at=_iso(published),
                published_raw=published,
                work_mode="remote",  # a remote-only board
                applicant_location=location,
                market=places.market(None, location),
            )
        )
    return vacancies


class WeWorkRemotely:
    name = "weworkremotely"
    enabled = True
    request_delay = 3.0  # seconds; one request per run anyway

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def collect(self, flt: SearchFilter, skip_detail: set[str]) -> Iterator[Vacancy]:
        # The feed carries descriptions, so skip_detail saves nothing here.
        items = parse_feed(self.http.get(FEED).content)
        log.info("weworkremotely: %d listings", len(items))
        yield from items
