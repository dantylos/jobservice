"""JenPráce.cz: HTML search results + detail pages with schema.org JobPosting data.

Search: /nabidky?subjects[]=<term>&locations[]=<id>. A term is the site's profession id
(e.g. "p1729" for "AI Engineer") when its autocomplete knows the keyword as a profession,
otherwise the keyword as free text: free text "AI Engineer" finds nothing, the profession
finds the real ads. Result pages are padded to 100 cards: cards after "Podívejte se i na jiné
nabídky…" are unrelated, and cards with an empty data-ii are the site's own ads; both are
dropped. There is no usable remote-only search (it redirects to Prague), so remote ads come
only from the city search.

robots.txt (checked 2026-12-19) allows /nabidky and /nabidka/ and forbids page_dbox and
infinityNextPage paging (only ?page=N is used) and /data/ (the autocompletes are
/data-professions.json and /data-locations.json, outside it). The user terms
(/obchodni-podminky-pro-uzivatele) say nothing about automated collection.
"""

import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlencode

from selectolax.lexbor import LexborHTMLParser

from jobservice import places
from jobservice.http import HttpClient
from jobservice.models import SearchFilter, Vacancy
from jobservice.sources.base import SearchGuard
from jobservice.text import clean, html_to_text, parse_czech_date

log = logging.getLogger(__name__)

BASE = "https://www.jenprace.cz"
# Text that starts the unrelated "similar offers" padding on a result page.
_PADDING = "Podívejte se i na jiné nabídky"
_SALARY = re.compile(r"(\d[\d\s]*)(?:\s*[–-]\s*(\d[\d\s]*))?\s*Kč")


@dataclass(slots=True)
class Card:
    id: str
    title: str
    url: str
    company: str | None
    city: str | None
    date_raw: str | None
    salary_min: float | None = None
    salary_max: float | None = None


def search_url(term: str, location_id: int | None, page: int) -> str:
    params = [("subjects[]", term)]
    if location_id is not None:
        params.append(("locations[]", str(location_id)))
    if page > 1:
        params.append(("page", str(page)))
    return f"{BASE}/nabidky?{urlencode(params)}"


def _first_name(text: str) -> str:
    """'Náborář / Náborářka' -> 'náborář'."""
    return text.split(" / ")[0].strip().casefold()


def profession_id(keyword: str, results: list[dict]) -> str | None:
    """The site's profession id named exactly like the keyword, if any."""
    for r in results:
        rid = str(r.get("id") or "")
        if rid.startswith("p") and _first_name(str(r.get("text") or "")) == keyword.casefold():
            return rid
    return None


def location_id(city: str, results: list[dict]) -> int | None:
    for r in results:
        if str(r.get("text") or "").casefold() == city.casefold():
            return int(r["id"])
    return None


def _salary(text: str) -> tuple[float | None, float | None]:
    m = _SALARY.search(text.replace("\xa0", " "))
    if not m:
        return None, None
    low = float(re.sub(r"\s", "", m.group(1)))
    high = float(re.sub(r"\s", "", m.group(2))) if m.group(2) else None
    return low, high


def card_date(raw: str | None, today: date) -> str | None:
    """'dnešní', 'včerejší' or 'Zveřejněno: 16. prosince' -> ISO date."""
    if raw and raw.casefold().startswith("včerejší"):
        raw = "včera"
    return parse_czech_date(raw, today)


def parse_search(html: str, page: int) -> tuple[list[Card], bool]:
    """Real result cards of one page, and whether a next page of real results exists."""
    cut = html.find(_PADDING)
    padded = cut >= 0
    tree = LexborHTMLParser(html[:cut] if padded else html)
    cards = []
    for art in tree.css("article[data-cy^='offer-slug']"):
        if not (art.attributes.get("data-ii") or "").strip():
            continue  # the site's own advert
        link = art.css_first("a[data-cy='offer-link-label']")
        title = art.css_first(".offer-link")
        if link is None or title is None or not art.attributes.get("id"):
            continue
        company = art.css_first(".company-name")
        city = art.css_first(".locality-name")
        when = art.css_first("[data-cy='offer-date-created']")
        reward = art.css_first("[data-cy='offer-label-reward']")
        low, high = _salary(reward.text()) if reward else (None, None)
        cards.append(
            Card(
                id=art.attributes["id"],
                title=clean(title.text()) or "",
                url=link.attributes.get("href") or "",
                company=clean(company.text()) if company else None,
                city=clean(city.text()) if city else None,
                date_raw=clean(when.text()) if when else None,
                salary_min=low,
                salary_max=high,
            )
        )
    has_next = not padded and tree.css_first(f"a[href*='page={page + 1}']") is not None
    return cards, has_next


def apply_detail(v: Vacancy, posting: dict) -> None:
    v.description_html = posting.get("description") or v.description_html
    v.description_text = html_to_text(v.description_html)
    v.company = places.company(posting) or v.company
    v.published_at = posting.get("datePosted") or v.published_at
    if places.is_remote(posting):
        v.work_mode = "remote"
    low, high, currency, period = places.salary(posting)
    if low or high:
        v.salary_min, v.salary_max, v.salary_currency, v.salary_period = (
            low,
            high,
            currency,
            period,
        )


class JenPrace:
    name = "jenprace"
    enabled = True
    request_delay = 2.0  # seconds; the home page is behind a Cloudflare check, stay gentle
    max_failures = 3  # in a row: the site is probably blocking, stop until next run

    def __init__(self, http: HttpClient, today: date | None = None) -> None:
        self.http = http
        self.today = today or date.today()

    def _autocomplete(self, kind: str, query: str) -> list[dict]:
        url = f"{BASE}/data-{kind}.json?" + urlencode(
            {"q": query, **({"t": "j"} if kind == "professions" else {})}
        )
        try:
            return self.http.get(url).json().get("results") or []
        except Exception as e:  # the search still works with free text / no city
            log.warning("jenprace %s lookup %r failed: %s", kind, query, e)
            return []

    def collect(self, flt: SearchFilter, skip_detail: set[str]) -> Iterator[Vacancy]:
        raw = os.getenv("JOBS_JENPRACE_KEYWORDS")
        keywords = [k.strip() for k in raw.split(",") if k.strip()] if raw else flt.keywords
        loc = location_id(flt.city, self._autocomplete("locations", flt.city)) if flt.city else None
        if flt.city and loc is None:
            log.warning("jenprace: city %r not found, searching the whole country", flt.city)
        seen: set[str] = set()
        failures = 0
        guard = SearchGuard(self.name)
        for keyword in keywords:
            term = profession_id(keyword, self._autocomplete("professions", keyword)) or keyword
            for page in range(1, flt.max_pages + 1):
                url = search_url(term, loc, page)
                log.info("jenprace: %s (%s)", url, keyword)
                with guard:
                    cards, has_next = parse_search(self.http.get(url).text, page)
                if guard.failed:
                    break  # go on with the next keyword
                for card in cards:
                    if card.id in seen:
                        continue
                    seen.add(card.id)
                    v = self._vacancy(card)
                    if card.id not in skip_detail:
                        try:
                            posting = places.job_posting(self.http.get(v.url).text)
                        except Exception as e:  # one broken page must not stop the run
                            log.warning("jenprace detail %s failed: %s", card.id, e)
                            failures += 1
                            if failures >= self.max_failures:
                                log.warning(
                                    "jenprace: %d failures in a row, the rest waits for the "
                                    "next run",
                                    failures,
                                )
                                return
                        else:
                            failures = 0
                            if posting:
                                apply_detail(v, posting)
                    yield v
                if not has_next or not cards:
                    break

    def _vacancy(self, card: Card) -> Vacancy:
        return Vacancy(
            source=self.name,
            external_id=card.id,
            title=card.title,
            url=card.url or f"{BASE}/nabidka/{card.id}/",
            company=card.company,
            city=card.city,
            published_raw=card.date_raw,
            published_at=card_date(card.date_raw, self.today),
            salary_min=card.salary_min,
            salary_max=card.salary_max,
            salary_currency="CZK" if card.salary_min else None,
            salary_period="month" if card.salary_min else None,
        )
