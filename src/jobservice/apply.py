"""Prepare applications for the vacancies marked "apply". Nothing is sent from this module.

For each vacancy: is it still open, where does one apply (the job board's form, the employer's
own site, an e-mail address), which CV goes with it, and an up-to-date cover letter. The result
is a row in `drafts` that the review page shows for confirmation.
"""

import logging
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from selectolax.lexbor import LexborHTMLParser

from jobservice import db, pitch
from jobservice.http import HttpClient
from jobservice.scoring import Runner
from jobservice.sources import SOURCES
from jobservice.sources.startupjobs import API as STARTUPJOBS_API
from jobservice.text import clean

log = logging.getLogger(__name__)

READY, CLOSED, PROBLEM = "ready", "closed", "problem"
LETTER_WORKERS = 3
MAX_LETTER_FAILURES = 3  # e.g. the usage limit is reached: leave the rest for the next run


@dataclass(slots=True, frozen=True)
class Check:
    """What the vacancy's page says now. `state`: READY = open, CLOSED, PROBLEM = can't tell."""

    state: str
    channel: str | None = None  # a value of db.CHANNELS
    url: str | None = None  # where to apply
    note: str | None = None


# ---- reading the pages ----------------------------------------------------------------
# Every rule needs positive evidence: an unknown page is a PROBLEM, never "closed" or "open".

_UNKNOWN = "не удалось понять, открыта ли вакансия: проверьте на сайте"


def check_jobscz(html: str, url: str) -> Check:
    for a in LexborHTMLParser(html).css("a[href]"):
        if not (clean(a.text()) or "").startswith("Odpovědět"):
            continue
        href = urljoin(url, a.attributes["href"])
        path = urlsplit(href).path
        if path.startswith(("/jof/", "/odpovedni-formular/")):
            return Check(READY, "board", href)
        return Check(READY, "company", href)  # /asmt/ and others: the employer's own form
    host = urlsplit(url).hostname or ""
    if host.endswith(".jobs.cz") and host not in ("www.jobs.cz", "beta.jobs.cz"):
        return Check(READY, "company", url)  # employer's template, its button is JavaScript
    return Check(PROBLEM, url=url, note=_UNKNOWN)


def check_startupjobs(offer: dict, url: str) -> Check:
    if not offer.get("state"):
        return Check(PROBLEM, url=url, note=_UNKNOWN)
    if offer["state"] != "published":
        return Check(CLOSED)
    if offer.get("applyUrl"):
        return Check(READY, "company", offer["applyUrl"])
    return Check(READY, "board", url)


def check_jenprace(html: str, url: str) -> Check:
    if "nabídka zde již není" in html:
        return Check(CLOSED)
    button = LexborHTMLParser(html).css_first("a.js-offer-do-reply")
    if button is None:
        return Check(PROBLEM, url=url, note=_UNKNOWN)
    href = button.attributes.get("href") or "#"
    if href.startswith("http"):
        return Check(READY, "company", href)
    return Check(READY, "board", url, "на форме есть reCAPTCHA")


def check_dou(html: str, url: str) -> Check:
    if "вакансія неактивна" in html:
        return Check(CLOSED)
    tree = LexborHTMLParser(html)
    if external := tree.css_first("a.replied-external[href]"):
        return Check(READY, "company", urljoin(url, external.attributes["href"]))
    if tree.css_first("a[href='#apply']"):
        return Check(READY, "board", url, "нужен вход в аккаунт DOU")
    return Check(PROBLEM, url=url, note=_UNKNOWN)


def check_djinni(html: str, url: str) -> Check:
    if "job ad is no longer active" in html:
        return Check(CLOSED)
    if LexborHTMLParser(html).css_first("#apply_form"):
        return Check(READY, "board", url, "нужен вход в аккаунт Djinni")
    return Check(PROBLEM, url=url, note=_UNKNOWN)


def check_other(html: str, url: str) -> Check:
    """Boards that link to the employer's site; without such a link nothing is certain."""
    for a in LexborHTMLParser(html).css("a[href^='http']"):
        href = a.attributes["href"]
        text = (clean(a.text()) or "").lower()
        if text.startswith("apply") and urlsplit(href).hostname != urlsplit(url).hostname:
            return Check(READY, "company", href)
    return Check(PROBLEM, url=url, note=_UNKNOWN)


_PAGE_CHECKS = {
    "jobscz": check_jobscz,
    "jenprace": check_jenprace,
    "dou": check_dou,
    "djinni": check_djinni,
}

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_NOT_FOR_CVS = re.compile(r"gdpr|privacy|dpo|osobni|no-?reply", re.I)


def email_in(text: str | None) -> str | None:
    """An address in the ad to send the CV to (not one for personal-data requests)."""
    for address in _EMAIL.findall(text or ""):
        if not _NOT_FOR_CVS.search(address):
            return address
    return None


def check(row: Mapping, http: HttpClient) -> Check:
    url = row["url"]
    try:
        if row["source"] == "startupjobs":
            offer = http.get(f"{STARTUPJOBS_API}/offers/{row['external_id']}").json()
            result = check_startupjobs(offer, url)
        else:
            resp = http.get(url)
            result = _PAGE_CHECKS.get(row["source"], check_other)(resp.text, str(resp.url))
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (404, 410):
            return Check(CLOSED)
        return Check(PROBLEM, url=url, note=f"сайт ответил {e.response.status_code}")
    except Exception as e:  # one broken page must not stop the run
        log.warning("vacancy %s: %s", row["id"], e)
        return Check(PROBLEM, url=url, note=f"страница не открылась: {str(e)[:100]}")
    address = email_in(row["description_text"])
    if result.state == READY and address:
        return Check(READY, "email", f"mailto:{address}", f"сайт: {result.url}")
    return result


# ---- CV -------------------------------------------------------------------------------


def cv_path(track: str | None, language: str, env: Mapping[str, str] = os.environ) -> Path | None:
    """The base CV for a track and the language of the letter: JOBS_CV_QA_EN, else JOBS_CV_QA."""
    track = (track or "").upper()
    value = env.get(f"JOBS_CV_{track}_{language.upper()}") or env.get(f"JOBS_CV_{track}")
    return Path(value).expanduser() if value else None


# ---- storage (table `drafts` is created in db.py) -------------------------------------


def save_draft(conn: sqlite3.Connection, vacancy_id: int, c: Check, cv: Path | None = None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO drafts (vacancy_id, state, channel, url, cv, note, checked_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            vacancy_id,
            c.state,
            c.channel,
            c.url,
            str(cv) if cv else None,
            c.note,
            datetime.now(UTC).isoformat(timespec="seconds"),
        ),
    )
    conn.commit()


def drafts(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    """Prepared applications that were not sent yet, by vacancy id."""
    rows = conn.execute(
        "SELECT * FROM drafts WHERE vacancy_id NOT IN (SELECT vacancy_id FROM applications)"
    )
    return {r["vacancy_id"]: r for r in rows}


def skip_closed(conn: sqlite3.Connection, market: str | None) -> int:
    """Move chosen vacancies that turned out to be closed to "skip". Returns how many."""
    closed = {vid: d for vid, d in drafts(conn).items() if d["state"] == CLOSED}
    chosen = db.list_vacancies(conn, db.Filters(status="apply", market=market), limit=100_000)
    ids = [r["id"] for r in chosen if r["id"] in closed]
    for vid in ids:
        day = closed[vid]["checked_at"][:10]
        db.set_status(conn, vid, "skip", f"Вакансия закрыта на сайте ({day})")
    return len(ids)


# ---- the run --------------------------------------------------------------------------


def _check_site(rows: list[dict], delay: float, http_factory, done: Callable[[], None]):
    """All vacancies of one site, one after another with the site's pause."""
    results = []
    with http_factory(delay=delay) as http:
        for row in rows:
            result = check(row, http)
            if result.state != READY:
                done()
            results.append((row, result))
    return results


def prepare(
    conn: sqlite3.Connection,
    market: str | None,
    profile: str,
    runner_factory: Callable[[], Runner],
    http_factory=HttpClient,
    delay: float = 1.0,
    progress: Callable[[int, int], None] = lambda done, total: None,
) -> dict[str, int]:
    """Check every chosen, not yet sent vacancy and prepare the open ones. The database is only
    touched from the calling thread; sites are read in parallel, each with its own pause."""
    chosen = db.list_vacancies(conn, db.Filters(status="apply", market=market), limit=100_000)
    rows = [dict(db.get_vacancy(conn, r["id"])) for r in chosen]
    stats = {READY: 0, CLOSED: 0, PROBLEM: 0}
    if not rows:
        return stats
    finished: list[None] = []  # list.append is atomic, so threads may share it

    def done() -> None:
        finished.append(None)
        progress(len(finished), len(rows))

    progress(0, len(rows))
    sites: dict[str, list[dict]] = {}
    for row in rows:
        sites.setdefault(row["source"], []).append(row)

    def save(row: dict, c: Check, cv: Path | None = None) -> None:
        save_draft(conn, row["id"], c, cv)
        stats[c.state] += 1

    to_write: list[tuple[dict, Check]] = []
    with ThreadPoolExecutor(len(sites)) as pool:
        checks = [
            pool.submit(
                _check_site,
                site_rows,
                max(delay, getattr(SOURCES.get(name), "request_delay", 0)),
                http_factory,
                done,
            )
            for name, site_rows in sites.items()
        ]
        for future in as_completed(checks):
            for row, result in future.result():
                if result.state == READY:
                    to_write.append((row, result))
                else:
                    save(row, result)

    failures: list[None] = []

    def write(row: dict) -> tuple[pitch.Pitch, str | None]:
        if len(failures) >= MAX_LETTER_FAILURES:
            raise RuntimeError("остановлено после нескольких ошибок подряд")
        runner = runner_factory()
        try:
            letter = pitch.generate(row, profile, runner)
        except Exception:
            failures.append(None)
            raise
        failures.clear()
        return letter, getattr(runner, "model_used", None)

    def finish(row: dict, c: Check, language: str) -> None:
        cv = cv_path(row["best_track"], language)
        if cv is None or not cv.is_file():
            missing = cv or f"JOBS_CV_{(row['best_track'] or '?').upper()} в .env"
            c = Check(PROBLEM, c.channel, c.url, f"не найдено резюме: {missing}")
            cv = None
        save(row, c, cv)
        done()

    with ThreadPoolExecutor(LETTER_WORKERS) as pool:
        letters = {}
        for row, result in to_write:
            stored = pitch.get_pitch(conn, row["id"])
            if stored and stored["input_hash"] == pitch.input_hash(row, profile):
                finish(row, result, stored["language"])  # up to date, maybe edited by hand
            else:
                letters[pool.submit(write, row)] = (row, result)
        for future in as_completed(letters):
            row, result = letters[future]
            try:
                letter, model = future.result()
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
                log.warning("letter for vacancy %d: %s", row["id"], e)
                note = f"письмо не написано: {str(e)[:150]}"
                save(row, Check(PROBLEM, result.channel, result.url, note))
                done()
                continue
            pitch.save_pitch(conn, row["id"], letter, model, pitch.input_hash(row, profile))
            finish(row, result, letter.language)
    log.info("applications: %(ready)d ready, %(closed)d closed, %(problem)d need a look", stats)
    return stats
