"""The application form: against a local copy of the Jobs.cz form, never the real site."""

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_web import request

from jobservice import apply, browser, db, pitch
from jobservice.browser import FAILED, FILLED, IDLE, SENT, UNKNOWN, Application, FormSession
from jobservice.models import Vacancy
from jobservice.web import App

FORM = """<!doctype html><meta charset=utf-8><main><h1>Tester &amp; QA</h1>
<form onsubmit="event.preventDefault(); fetch('/submit', {method:'POST'}).then(
  () => { if (!STUCK) location.href = '/form/odeslano/?applicationId=1'; })">
<input name=firstName required><input name=surname required><input name=email type=email required>
<input name=phone type=tel><textarea name=text></textarea>
<input name=cv type=file onchange="fetch('/upload', {method:'POST'});
  document.getElementById('f').textContent = this.files[0].name + ' Soubor byl úspěšně nahrán'">
<span id=f></span>
<input type=checkbox name="almaGdprConsent.hasAlmaCareerCentralConsent">
<button type=button onclick="document.getElementById('more').hidden = false">Odhlásit z odběru se
můžete kdykoli.</button>
<div id=more hidden><input type=checkbox name="almaGdprConsent.hasBusinessAdvertsOptOut"></div>
EXTRA<button type=submit>Odeslat odpověď</button></form></main>"""

# The other version of the form: other names, no <main>, and the CV goes out with the form.
CLASSIC_FORM = """<!doctype html><meta charset=utf-8><h1>Tester &amp; QA</h1>
<form name=jobad_application onsubmit="event.preventDefault();
  const trap = this.elements['jobad_application[hp_field_input]'].value
    || this.elements['jobad_application[hp_field_checkbox]'].checked;
  fetch(trap ? '/trap' : '/submit', {method:'POST'}).then(
  () => { if (!STUCK) location.href = '/odpoved-odeslana/1/?rps=0'; })">
<input name="jobad_application[firstName]" required>
<input name="jobad_application[surname]" required>
<input name="jobad_application[email]" type=email required>
<input name="jobad_application[phone]" type=tel>
<textarea name="jobad_application[coverLetter]"></textarea>
<div data-component=application-custom-cv><input id=customCvs name="jobad_application[customCvs]"
  type=file onchange="this.name += '[]'; this.nextElementSibling.innerHTML =
    '<li>' + this.files[0].name + '</li>'"><ul></ul></div>
<input type=checkbox name="jobad_application[acceptTerms]">
<input type=checkbox name="jobad_application[lmcTermsAccepted]">
<a href="#" data-component=application-optout-business-ads-link
  onclick="document.getElementById('more').hidden = false; return false">odhlásit</a>
<div id=more hidden><input type=checkbox name="jobad_application[optoutBusinessAdverts]"></div>
EXTRA<button type=submit>Odeslat odpověď</button><button type=button hidden>Odeslat</button>
<div style="position:absolute;left:-999px"><input name="jobad_application[hp_field_input]">
<input type=checkbox name="jobad_application[hp_field_checkbox]"></div></form>"""


class Site:
    def __init__(self, form):
        self.posts, self.extra, self.stuck = [], "", False
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                html = form.replace("EXTRA", site.extra)
                html = html.replace("STUCK", str(site.stuck).lower())
                self._answer("<h1>Odesláno</h1>" if "odesl" in self.path else html)

            def do_POST(self):
                site.posts.append(self.path)
                self._answer("ok")

            def _answer(self, text):
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(text.encode())

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/form"


@pytest.fixture(params=[FORM, CLASSIC_FORM], ids=["new", "classic"])
def site(request):
    s = Site(request.param)
    s.uploads_first = request.param is FORM
    yield s
    s.server.shutdown()


@pytest.fixture
def make(tmp_path, site):
    cv = tmp_path / "cv.pdf"
    cv.write_bytes(b"%PDF-1.4")

    def application(title="Tester & QA"):
        return Application(1, title, site.url, "Dobrý den,\n\ntext", cv, "Jan", "Novák",
                           "jan@example.com", "+420 601 000 000")  # fmt: skip

    return application


@pytest.fixture(scope="module")
def has_browser():
    try:
        with browser.sync_playwright() as p:
            p.chromium.launch(
                executable_path=browser.browser_path(), headless=True, chromium_sandbox=True
            ).close()
    except Exception as e:
        pytest.skip(f"no usable browser: {e}")


def wait(session, *states, timeout=20):
    end = time.monotonic() + timeout
    while session.state not in states:
        assert time.monotonic() < end, session.status()
        time.sleep(0.05)


def test_nothing_leaves_before_the_confirmation(has_browser, site, make):
    sent = []
    s = FormSession(sent.append, headless=True)
    assert s.start(make())
    wait(s, FILLED, FAILED)
    assert s.state == FILLED, s.message
    assert site.posts == []  # not even the CV
    assert not s.start(make())  # one at a time
    assert not s.confirm(2)  # another vacancy's button
    assert s.confirm(1)
    assert not s.confirm(1)  # a double click does not send twice
    s.thread.join(30)
    assert (s.state, sent) == (SENT, [1])
    assert site.posts == (["/upload", "/submit"] if site.uploads_first else ["/submit"])


def test_cancel_sends_nothing(has_browser, site, make):
    s = FormSession(lambda _: pytest.fail("sent"), headless=True)
    s.start(make())
    wait(s, FILLED)
    s.cancel(1)
    s.thread.join(20)
    assert s.state == IDLE and site.posts == [] and not s.confirm(1)


@pytest.mark.parametrize(
    ("title", "extra", "message"),
    [
        ("Accountant", "", "другой вакансии"),
        ("Tester & QA", "<label>Plat <input name=q required></label>", "Plat"),
    ],
)
def test_wrong_vacancy_or_unknown_question_stops(has_browser, site, make, title, extra, message):
    site.extra = extra
    s = FormSession(lambda _: pytest.fail("sent"), headless=True)
    s.start(make(title))
    s.thread.join(30)
    assert s.state == FAILED and message in s.message and site.posts == []


def test_submit_without_the_sent_page_is_unknown(has_browser, site, make, monkeypatch):
    site.stuck = True
    monkeypatch.setattr(browser, "submit", lambda page, layout: False)
    s = FormSession(lambda _: pytest.fail("marked as sent"), headless=True)
    s.start(make())
    wait(s, FILLED)
    s.confirm(1)
    wait(s, UNKNOWN)
    assert not s.confirm(1)


@pytest.mark.parametrize(
    ("url", "ok"),
    [
        ("https://www.jobs.cz/jof/1/?rps=0", True),
        ("https://beta.jobs.cz/odpovedni-formular/ab/", True),
        ("https://www.jobs.cz/asmt/index.jsp", False),
        ("https://evil.cz/jof/1/", False),
        ("http://www.jobs.cz/jof/1/", False),
        (None, False),
    ],
)
def test_fillable(url, ok):
    assert browser.fillable(url) is ok


def test_applicant_needs_every_detail():
    env = {"JOBS_APPLICANT_FIRST_NAME": "Jan", "JOBS_APPLICANT_LAST_NAME": "Novák",
           "JOBS_APPLICANT_EMAIL": "j@x.cz", "JOBS_APPLICANT_PHONE": "601"}  # fmt: skip
    assert browser.applicant(env)["last_name"] == "Novák"
    with pytest.raises(browser.FormError, match="PHONE"):
        browser.applicant({**env, "JOBS_APPLICANT_PHONE": " "})


# ---- the page --------------------------------------------------------------------------

OWN = {"HTTP_ORIGIN": "http://127.0.0.1:8000"}


class FakeSession:
    def __init__(self):
        self.state, self.vacancy_id, self.calls = IDLE, None, []

    def status(self):
        return {"state": self.state, "vacancy_id": self.vacancy_id, "message": None}

    def start(self, a):
        self.calls.append(("start", a))
        self.state, self.vacancy_id = FILLED, a.vacancy_id
        return True

    def confirm(self, vacancy_id):
        self.calls.append(("confirm", vacancy_id))
        return self.state == FILLED and vacancy_id == self.vacancy_id

    def cancel(self, vacancy_id):
        self.calls.append(("cancel", vacancy_id))


@pytest.fixture
def app(tmp_path, monkeypatch):
    for k in ("FIRST_NAME", "LAST_NAME", "EMAIL", "PHONE"):
        monkeypatch.setenv(f"JOBS_APPLICANT_{k}", "x")
    path = tmp_path / "jobs.db"
    conn = db.connect(path)
    db.upsert(conn, Vacancy(source="jobscz", external_id="1", title="QA", url="https://x/1",
                            company="Acme"))  # fmt: skip
    db.set_status(conn, 1, "apply")
    url = "https://www.jobs.cz/jof/1/"
    apply.save_draft(conn, 1, apply.Check(apply.READY, "board", url), tmp_path / "cv.pdf")
    pitch.save_pitch(conn, 1, pitch.Pitch("cs", "Dopis"), "m", "h")
    a = App(path, profile_path=tmp_path / "none.md")
    a.form = FakeSession()
    yield a, conn
    conn.close()


def test_page_fill_then_confirm(app):
    a, conn = app
    html = request(a, "GET", "/v/1")[2]
    assert "Заполнить форму" in html and "Подтвердить и отправить" not in html
    assert request(a, "POST", "/v/1/fill", headers=OWN)[0] == "303 See Other"
    started = a.form.calls[0][1]
    assert (started.letter, started.title, started.cv.name) == ("Dopis", "QA", "cv.pdf")
    html = request(a, "GET", "/v/1")[2]
    assert "Подтвердить и отправить" in html and "Компания: Acme" in html
    assert request(a, "POST", "/v/1/send", headers=OWN)[0] == "303 See Other"
    a._sent(1)
    assert db.list_applied(conn)[0]["channel"] == "board"
    # already sent: neither button works again
    assert request(a, "POST", "/v/1/fill", headers=OWN)[0] == "409 Conflict"
    assert request(a, "POST", "/v/1/send", headers=OWN)[0] == "409 Conflict"


def test_page_refuses_foreign_or_missing_origin_and_unprepared(app):
    a, conn = app
    for headers in (None, {"HTTP_ORIGIN": "https://evil.x"}):
        assert request(a, "POST", "/v/1/send", headers=headers)[0] == "403 Forbidden"
    conn.execute("DELETE FROM drafts")
    conn.commit()
    assert request(a, "POST", "/v/1/fill", headers=OWN)[0] == "409 Conflict"
    assert a.form.calls == []
