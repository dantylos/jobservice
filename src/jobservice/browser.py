"""Fill in the Jobs.cz application form in a visible browser window and send it only after the
user confirmed that one application on the review page.

One application at a time. A worker thread owns the browser (Playwright objects may only be used
in the thread that made them); the web page talks to it through `FormSession`.
"""

import logging
import os
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

from jobservice.filters import _normalize

log = logging.getLogger(__name__)

IDLE, FILLING, FILLED, SENDING = "idle", "filling", "filled", "sending"
SENT, UNKNOWN, FAILED = "sent", "unknown", "failed"
BUSY = (FILLING, FILLED, SENDING)

CONFIRM_TIMEOUT = 15 * 60  # seconds the filled form waits for the user
# The page after a sent form: .../odpovedni-formular/<id>/odeslano/?applicationId=...
SENT_PATHS = ("/odeslano", "/odpoved-odeslana")

_BROWSERS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
)


class FormError(Exception):
    """The form can't be filled in as expected; nothing was sent."""


@dataclass(slots=True, frozen=True)
class Application:
    vacancy_id: int
    title: str
    url: str
    letter: str
    cv: Path
    first_name: str
    last_name: str
    email: str
    phone: str


def applicant(env: Mapping[str, str] = os.environ) -> dict[str, str]:
    """Contact details from JOBS_APPLICANT_*; all of them are needed."""
    keys = ("first_name", "last_name", "email", "phone")
    values = {k: env.get(f"JOBS_APPLICANT_{k.upper()}", "").strip() for k in keys}
    if missing := [f"JOBS_APPLICANT_{k.upper()}" for k, v in values.items() if not v]:
        raise FormError("не заполнено в .env: " + ", ".join(missing))
    return values


def browser_path(env: Mapping[str, str] = os.environ) -> str:
    """JOBS_BROWSER_PATH or the first installed Chromium-based browser."""
    for path in filter(None, (env.get("JOBS_BROWSER_PATH"), *_BROWSERS)):
        if Path(path).is_file():
            return path
    raise FormError("не найден браузер: укажите JOBS_BROWSER_PATH в .env")


def fillable(url: str | None) -> bool:
    """Only the standard Jobs.cz form is known here."""
    parts = urlsplit(url or "")
    return (
        parts.scheme == "https"
        and parts.hostname in ("www.jobs.cz", "beta.jobs.cz")
        and parts.path.startswith(("/jof/", "/odpovedni-formular/"))
    )


# ---- the form --------------------------------------------------------------------------

_OPT_OUT = "almaGdprConsent.hasBusinessAdvertsOptOut"
_CONSENTS = ("almaGdprConsent.hasAlmaCareerCentralConsent", "hasCompanyGdprConsentGranted")


def _field(page: Page, name: str):
    return page.locator(f'form [name="{name}"]')


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", _normalize(text)))


def _wrong_fields(page: Page, texts: Mapping[str, str]) -> list[str]:
    wrong = []
    for name, value in texts.items():
        got = _field(page, name).input_value()
        # The site may reformat the phone number, so only its digits are compared.
        same = _digits(got).endswith(_digits(value)[-9:]) if name == "phone" else got == value
        if not same:
            wrong.append(name)
    return wrong


def fill(page: Page, a: Application) -> None:
    """Fill in everything except the CV and read it back. Nothing leaves the browser: the site
    uploads a file as soon as it is chosen, so the CV waits for the confirmation (attach)."""
    page.goto(a.url, wait_until="load")
    try:
        _field(page, "firstName").wait_for(timeout=15_000)
    except PlaywrightError as e:
        raise FormError("на странице нет ожидаемой формы, подайтесь вручную") from e
    if _words(a.title) not in _words(page.locator("main").inner_text()):
        raise FormError("форма открылась для другой вакансии")
    # Decline optional cookies if asked; the banner may also cover the button.
    decline = page.get_by_role("button", name=re.compile("odmítnout|nezbytn", re.I))
    if decline.count() and decline.first.is_visible():
        decline.first.click()

    texts = {"firstName": a.first_name, "surname": a.last_name, "email": a.email,
             "phone": a.phone, "text": a.letter}  # fmt: skip
    # While the page's scripts are still starting they may reset the fields: fill until it stays.
    for _ in range(5):
        for name, value in texts.items():
            _field(page, name).fill(value)
        page.wait_for_timeout(700)
        if not _wrong_fields(page, texts):
            break
    # Sending also subscribes to job e-mails unless a box in a folded section is ticked.
    opt_out = _field(page, _OPT_OUT)
    unfold = page.get_by_role("button", name=re.compile("Odhlásit z.odběru"))
    for _ in range(4):
        try:
            opt_out.check(timeout=2_000)
            break
        except PlaywrightError:  # still folded (its size alone does not tell)
            if unfold.count():
                unfold.click(timeout=5_000)
                page.wait_for_timeout(600)
    if wrong := _wrong_fields(page, texts):
        raise FormError("поля заполнились неверно: " + ", ".join(wrong))
    if not opt_out.is_checked():
        raise FormError("не удалось отказаться от рассылки")
    for name in _CONSENTS:
        box = _field(page, name)
        if box.count() and box.is_checked():
            raise FormError("на форме отмечено лишнее согласие")
    check_complete(page)


def attach(page: Page, cv: Path) -> None:
    """Choose the CV and wait for the site to upload it. Only after the confirmation."""
    form = page.locator("form:has([name=firstName])")
    _field(page, "cv").set_input_files(cv)
    try:
        form.get_by_text("Soubor byl úspěšně nahrán").first.wait_for(timeout=45_000)
    except PlaywrightError as e:
        raise FormError("резюме не загрузилось, отклик не отправлен") from e
    if cv.name not in form.inner_text():
        raise FormError("на форме другое резюме, отклик не отправлен")


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def check_complete(page: Page) -> None:
    """The browser's own check: a required question we don't know must stop the sending."""
    missing = page.locator("form:has([name=firstName])").evaluate(
        "f => [...f.elements].filter(e => e.willValidate && !e.checkValidity())"
        ".map(e => (e.labels && e.labels[0] && e.labels[0].innerText) || e.name)"
    )
    if missing:
        raise FormError("не заполнены обязательные поля: " + ", ".join(missing))


def _is_sent_page(url: str) -> bool:
    return any(path in urlsplit(url).path for path in SENT_PATHS)


def submit(page: Page) -> bool:
    """Press the button once. True only when the site shows its "sent" page."""
    page.locator("form:has([name=firstName]) button[type=submit]").click(timeout=10_000)
    try:
        page.wait_for_url(_is_sent_page, timeout=30_000)
    except PlaywrightError:
        return False
    return True


# ---- the session -----------------------------------------------------------------------


class FormSession:
    def __init__(self, on_sent: Callable[[int], None], headless: bool = False) -> None:
        self.on_sent = on_sent
        self.headless = headless
        self.state = IDLE
        self.vacancy_id: int | None = None
        self.message: str | None = None
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._send = threading.Event()
        self._cancel = threading.Event()

    def status(self) -> dict:
        return {"state": self.state, "vacancy_id": self.vacancy_id, "message": self.message}

    def _set(self, state: str, message: str | None = None) -> None:
        self.state, self.message = state, message

    def start(self, a: Application) -> bool:
        """Open the window and fill in the form; False while another application is open."""
        with self._lock:
            if self.state in BUSY or (self.thread and self.thread.is_alive()):
                return False
            self._send.clear()
            self._cancel.clear()
            self.vacancy_id = a.vacancy_id
            self._set(FILLING)
            self.thread = threading.Thread(target=self._run, args=(a,), daemon=True)
            self.thread.start()
        return True

    def confirm(self, vacancy_id: int) -> bool:
        """The user's go-ahead for exactly this filled form. Works once."""
        with self._lock:
            if self.state != FILLED or self.vacancy_id != vacancy_id:
                return False
            self._set(SENDING)
            self._send.set()
        return True

    def cancel(self, vacancy_id: int) -> None:
        with self._lock:
            if self.vacancy_id == vacancy_id and self.state in (FILLING, FILLED):
                self._cancel.set()

    def _run(self, a: Application) -> None:
        pressed = False
        try:
            with sync_playwright() as p:
                # A clean temporary profile: the user's own browser data is not touched.
                browser = p.chromium.launch(
                    executable_path=browser_path(), headless=self.headless, chromium_sandbox=True
                )
                page = browser.new_page(no_viewport=not self.headless)
                fill(page, a)
                with self._lock:
                    if not self._cancel.is_set():
                        self._set(FILLED)
                for _ in range(CONFIRM_TIMEOUT * 2):
                    if self._send.is_set() or self._cancel.is_set():
                        break
                    page.wait_for_timeout(500)  # also raises when the window was closed
                with self._lock:
                    if not self._send.is_set():
                        self._set(IDLE)
                        return
                attach(page, a.cv)
                check_complete(page)
                pressed = True
                if submit(page):
                    self._set(SENT)
                    self.on_sent(a.vacancy_id)
                else:
                    self._set(UNKNOWN, "сайт не показал подтверждение: проверьте почту")
                    page.wait_for_timeout(60_000)  # leave the page open to look at
        except FormError as e:
            self._set(FAILED, str(e))
        except Exception as e:
            log.warning("application form for vacancy %d: %s", a.vacancy_id, e)
            if self.state == SENT:
                return
            if pressed:
                if self.state != UNKNOWN:
                    self._set(UNKNOWN, "отправка прервалась: проверьте почту, ушёл ли отклик")
            else:
                self._set(FAILED, "окно закрыто или страница не ответила, отклик не отправлен")
