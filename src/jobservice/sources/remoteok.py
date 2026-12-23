"""Remote OK (remote-only job board) via its public JSON API.

API: https://remoteok.com/api returns the latest ~100 listings with full descriptions, so
one request per run is enough. The first element is the API's terms, not a job: link back
to the listing on Remote OK and name Remote OK as the source. The review page does both
(the vacancy link is the remoteok.com URL, the source label says "Remote OK").
robots.txt (checked 2026-12-21) allows all paths; its content signals say search=yes,
ai-train=no and say nothing about ai-input (scoring by a model), which is neither allowed
nor forbidden there. Owner's decision 2026-12-22: connect it.

The API serves text that was UTF-8 decoded as Latin-1 ("HealthÂ®"); `fix_text` undoes that.
"""

import html as htmllib
import logging
from collections.abc import Iterator

from jobservice import places
from jobservice.http import HttpClient
from jobservice.models import SearchFilter, Vacancy
from jobservice.text import html_to_text

log = logging.getLogger(__name__)

API = "https://remoteok.com/api"
_MOJIBAKE = ("Ã", "Â", "â€", "â„")


def fix_text(text: str | None) -> str | None:
    """Undo UTF-8 read as Latin-1/cp1252; leave text alone when that is not what happened."""
    if not text or not any(m in text for m in _MOJIBAKE):
        return text
    for codec in ("latin-1", "cp1252"):
        try:
            return text.encode(codec).decode("utf-8")
        except UnicodeError:
            continue
    return text


def _amount(value) -> float | None:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None  # 0 = not stated


def from_job(job: dict) -> Vacancy | None:
    job_id = str(job.get("id") or "").strip()
    url = str(job.get("url") or "").strip()
    if not job_id or not url:
        return None
    low, high = _amount(job.get("salary_min")), _amount(job.get("salary_max"))
    location = (fix_text(job.get("location")) or "").strip() or None
    description = fix_text(job.get("description")) or None
    title = htmllib.unescape(fix_text(job.get("position")) or "").strip()
    company = htmllib.unescape(fix_text(job.get("company")) or "").strip()
    return Vacancy(
        source="remoteok",
        external_id=job_id,
        title=title or url,
        company=company or None,
        url=url.replace("://remoteOK.com", "://remoteok.com"),
        description_html=description,
        description_text=html_to_text(description),
        published_at=job.get("date") or None,
        published_raw=job.get("date") or None,
        salary_min=low,
        salary_max=high,
        salary_currency="USD" if low or high else None,
        salary_period="year" if low or high else None,
        work_mode="remote",  # a remote-only board
        applicant_location=location,
        market=places.market(None, location),
    )


def parse_api(data: list) -> list[Vacancy]:
    jobs = [j for j in data if isinstance(j, dict) and "legal" not in j]
    return [v for v in map(from_job, jobs) if v]


class RemoteOk:
    name = "remoteok"
    enabled = True
    request_delay = 3.0  # seconds; one request per run anyway

    def __init__(self, http: HttpClient) -> None:
        self.http = http

    def collect(self, flt: SearchFilter, skip_detail: set[str]) -> Iterator[Vacancy]:
        # The API carries descriptions, so skip_detail saves nothing here.
        items = parse_api(self.http.get(API).json())
        log.info("remoteok: %d listings", len(items))
        yield from items
