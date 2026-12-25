"""Preparing applications: is the ad open, where to apply, which CV, which letter."""

import json

import httpx
import pytest
from test_web import request

from jobservice import apply, db, pitch
from jobservice.apply import CLOSED, PROBLEM, READY
from jobservice.http import HttpClient
from jobservice.models import Vacancy
from jobservice.web import App

PROFILE = "AI CV\nQA CV\nHR CV"
LETTER = {"language": "cs", "text": "Dobrý den, ..."}
JOBS = "https://www.jobs.cz/rpd/1/"


def odpovedet(href: str) -> str:
    return (
        f'<a class="Button" href="{href}"> Odpovědět </a><a href="/osobni/">Historie odpovědí</a>'
    )


@pytest.mark.parametrize(
    ("html", "url", "expected"),
    [
        (odpovedet("https://www.jobs.cz/jof/1/?rps=0"), JOBS,
         (READY, "board", "https://www.jobs.cz/jof/1/?rps=0")),
        (odpovedet("/odpovedni-formular/ab/?rps=1"), "https://beta.jobs.cz/nabidka/ab/",
         (READY, "board", "https://beta.jobs.cz/odpovedni-formular/ab/?rps=1")),
        (odpovedet("https://firma.jobs.cz/asmt/index.jsp?advId=1"), JOBS,
         (READY, "company", "https://firma.jobs.cz/asmt/index.jsp?advId=1")),
        ("<html></html>", "https://csas.jobs.cz/detail-pozice?id=1",
         (READY, "company", "https://csas.jobs.cz/detail-pozice?id=1")),
        ("<html></html>", JOBS, (PROBLEM, None, JOBS)),
    ],
)  # fmt: skip
def test_check_jobscz(html, url, expected):
    c = apply.check_jobscz(html, url)
    assert (c.state, c.channel, c.url) == expected


@pytest.mark.parametrize(
    ("offer", "state", "channel"),
    [
        ({"state": "published", "applyUrl": None}, READY, "board"),
        ({"state": "published", "applyUrl": "https://firm/apply"}, READY, "company"),
        ({"state": "expired"}, CLOSED, None),
        ({"state": "paused"}, CLOSED, None),
        ({}, PROBLEM, None),
    ],
)
def test_check_startupjobs(offer, state, channel):
    c = apply.check_startupjobs(offer, "https://x")
    assert (c.state, c.channel) == (state, channel)


@pytest.mark.parametrize(
    ("func", "html", "state", "channel"),
    [
        (apply.check_dou, "QA (вакансія неактивна)", CLOSED, None),
        (apply.check_dou, '<a class="replied-external" href="https://dou.ua/goto/?id=1">x</a>',
         READY, "company"),
        (apply.check_dou, '<a href="#apply">Відгукнутися</a>', READY, "board"),
        (apply.check_dou, "<p>?</p>", PROBLEM, None),
        (apply.check_djinni, "The job ad is no longer active", CLOSED, None),
        (apply.check_djinni, '<form id="apply_form"></form>', READY, "board"),
        (apply.check_djinni, "<p>?</p>", PROBLEM, None),
        (apply.check_jenprace, "Tato nabídka zde již není", CLOSED, None),
        (apply.check_jenprace, '<a class="js-offer-do-reply" href="#">Odpovědět</a>',
         READY, "board"),
        (apply.check_jenprace, '<a class="js-offer-do-reply" href="https://firm/x">O</a>',
         READY, "company"),
        (apply.check_jenprace, "<p>?</p>", PROBLEM, None),
        (apply.check_other, '<a href="https://greenhouse.io/j/1">Apply for job</a>',
         READY, "company"),
        (apply.check_other, '<a href="https://x/apply">Apply</a>', PROBLEM, None),
    ],
)  # fmt: skip
def test_check_other_sites(func, html, state, channel):
    c = func(html, "https://x/job")
    assert (c.state, c.channel) == (state, channel)


def test_email_in_ad_but_not_the_privacy_contact():
    assert apply.email_in("CV na hr@firma.cz.") == "hr@firma.cz"
    assert apply.email_in("Dotazy: gdpr@firma.cz") is None
    assert apply.email_in(None) is None


def test_cv_by_track_and_language():
    env = {"JOBS_CV_QA": "/cv/qa.pdf", "JOBS_CV_QA_EN": "/cv/qa-en.pdf"}
    assert str(apply.cv_path("qa", "en", env)) == "/cv/qa-en.pdf"
    assert str(apply.cv_path("qa", "cs", env)) == "/cv/qa.pdf"
    assert apply.cv_path("ai", "cs", env) is None
    assert apply.cv_path(None, "cs", env) is None


# ---- the run --------------------------------------------------------------------------


class FakeRunner:
    model_used = "fake"

    def __init__(self, error=None):
        self.error = error
        self.calls = 0

    def __call__(self, system, prompt, schema):
        self.calls += 1
        if self.error:
            raise self.error
        return LETTER


PAGES = {
    "/rpd/1/": httpx.Response(200, text=odpovedet("https://www.jobs.cz/jof/1/")),
    "/rpd/2/": httpx.Response(404),
    "/rpd/3/": httpx.Response(200, text="<html></html>"),
    "/companies/x/4/": httpx.Response(200, text="(вакансія неактивна)"),
}


def fake_http(delay=0):
    def handler(req):
        page = PAGES[req.url.path]
        return httpx.Response(page.status_code, text=page.text)

    return HttpClient(delay=0, retries=1, transport=httpx.MockTransport(handler))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    cv = tmp_path / "cv-qa.pdf"
    cv.write_bytes(b"%PDF")
    monkeypatch.setenv("JOBS_CV_QA", str(cv))
    monkeypatch.delenv("JOBS_CV_QA_CS", raising=False)
    path = tmp_path / "jobs.db"
    conn = db.connect(path)
    for i in (1, 2, 3):
        url = f"https://www.jobs.cz/rpd/{i}/"
        db.upsert(conn, Vacancy(source="jobscz", external_id=str(i), title=f"Tester {i}",
                                url=url, description_text="ad"))  # fmt: skip
    db.upsert(conn, Vacancy(source="dou", external_id="4", title="UA QA", market="ua",
                            url="https://jobs.dou.ua/companies/x/4/"))  # fmt: skip
    for i in (1, 2, 3, 4):
        conn.execute(
            "INSERT INTO scores VALUES (?, 70, 'qa', 1, 70, 1, 'low', '[]', '[]', 'm', '2', 'h', "
            "'2026-12-25', NULL)",
            (i,),
        )
        db.set_status(conn, i, "apply")
    profile = tmp_path / "profile.md"
    profile.write_text(PROFILE)
    yield conn, path, profile, cv
    conn.close()


def run(conn, runner, market=None):
    return apply.prepare(conn, market, PROFILE, lambda: runner, fake_http)


def test_prepare_checks_all_and_writes_letters_only_for_open_ones(setup):
    conn, _, _, cv = setup
    runner = FakeRunner()
    seen = []
    stats = apply.prepare(conn, None, PROFILE, lambda: runner, fake_http,
                          progress=lambda *p: seen.append(p))  # fmt: skip
    assert stats == {READY: 1, CLOSED: 2, PROBLEM: 1}
    drafts = apply.drafts(conn)
    assert {i: d["state"] for i, d in drafts.items()} == {
        1: READY, 2: CLOSED, 3: PROBLEM, 4: CLOSED}  # fmt: skip
    assert (drafts[1]["channel"], drafts[1]["cv"]) == ("board", str(cv))
    assert runner.calls == 1 and pitch.get_pitch(conn, 1)["text"] == LETTER["text"]
    assert seen[0] == (0, 4) and max(seen) == (4, 4)


def test_prepare_only_one_market_and_reuses_a_current_letter(setup):
    conn, *_ = setup
    runner = FakeRunner()
    run(conn, runner, "cz")
    assert 4 not in apply.drafts(conn)
    v = db.get_vacancy(conn, 1)
    assert pitch.save_edited(conn, 1, "Moje slova", pitch.input_hash(v, PROFILE))
    run(conn, runner, "cz")
    assert runner.calls == 1 and pitch.get_pitch(conn, 1)["text"] == "Moje slova"


def test_failed_letter_or_missing_cv_is_a_problem_not_ready(setup, monkeypatch):
    conn, *_ = setup
    run(conn, FakeRunner(RuntimeError("limit")))
    d = apply.drafts(conn)[1]
    assert d["state"] == PROBLEM and "limit" in d["note"]
    monkeypatch.setenv("JOBS_CV_QA", "/nowhere/cv.pdf")
    run(conn, FakeRunner())
    d = apply.drafts(conn)[1]
    assert d["state"] == PROBLEM and "/nowhere/cv.pdf" in d["note"] and d["cv"] is None


def test_skip_closed_and_sent_drafts_disappear(setup):
    conn, *_ = setup
    run(conn, FakeRunner())
    assert apply.skip_closed(conn, "cz") == 1  # the Ukrainian one is on the other tab
    v = db.get_vacancy(conn, 2)
    assert v["status"] == "skip" and v["status_reason"].startswith("Вакансия закрыта на сайте")
    assert db.get_vacancy(conn, 4)["status"] == "apply"
    db.mark_applied(conn, 1, "board")
    assert 1 not in apply.drafts(conn)


# ---- the page -------------------------------------------------------------------------


@pytest.fixture
def app(setup):
    _, path, profile, _ = setup
    a = App(path, runner=FakeRunner(), profile_path=profile)
    a.http_factory = fake_http
    return a


def test_page_prepares_in_the_background_and_shows_the_result(app):
    _, _, html = request(app, "GET", "/", "status=apply")
    assert "Автоподача" in html and "Ничего не отправляет" in html
    app.start_preparing("cz").join(10)
    assert json.loads(request(app, "GET", "/prepare")[2])["running"] is False

    _, _, html = request(app, "GET", "/", "status=apply")
    assert "Готово к отправке" in html and "cv-qa.pdf" in html and "Убрать закрытые: 1" in html
    assert html.index("Tester 1") < html.index("Tester 3") < html.index("Tester 2")
    _, _, html = request(app, "GET", "/v/1", "status=apply")
    assert 'href="https://www.jobs.cz/jof/1/"' in html

    status, headers, _ = request(app, "POST", "/closed", form={"market": "cz"})
    assert status == "303 See Other" and headers["Location"] == "/?status=apply"
    assert "Tester 2" not in request(app, "GET", "/", "status=apply")[2]


def test_only_one_run_at_a_time_and_errors_are_shown(app, tmp_path):
    app.run = {**app.run, "running": True, "done": 2, "total": 5}
    assert app.start_preparing("cz") is None
    assert "2 из 5" in request(app, "GET", "/", "status=apply")[2]
    app.run = {**app.run, "running": False}
    app.profile_path = tmp_path / "missing.md"
    app.start_preparing("cz").join(10)
    assert "Ошибка" in request(app, "GET", "/", "status=apply")[2]


def test_edited_text_is_saved_and_not_stale(app, setup):
    assert request(app, "POST", "/v/1/text", form={"text": "x"})[0] == "404 Not Found"
    request(app, "POST", "/v/1/pitch")
    assert request(app, "POST", "/v/1/text", form={"text": "Můj text\r\nřádek"})[0] == "200 OK"
    assert pitch.get_pitch(setup[0], 1)["text"] == "Můj text\nřádek"
    assert "устарело" not in request(app, "GET", "/v/1")[2]
    assert request(app, "POST", "/v/1/text", form={"text": ""})[0] == "400 Bad Request"
    assert request(app, "POST", "/v/1/text", form={"text": "x" * 6001})[0] == "400 Bad Request"


def test_unsafe_apply_link_is_not_rendered(app, setup):
    apply.save_draft(setup[0], 1, apply.Check(READY, "company", "javascript:alert(1)"))
    _, _, html = request(app, "GET", "/v/1", "status=apply")
    assert "Готово к отправке" in html and "javascript:alert" not in html


@pytest.mark.parametrize("path", ["/prepare", "/closed", "/v/1/text"])
def test_actions_refuse_other_sites(app, path):
    evil = {"HTTP_ORIGIN": "https://evil.x"}
    assert request(app, "POST", path, form={"text": "x"}, headers=evil)[0] == "403 Forbidden"
    # DNS rebinding: Origin and Host agree, but the name is not ours
    rebound = {"HTTP_ORIGIN": "http://evil.x:8000", "HTTP_HOST": "evil.x:8000"}
    assert request(app, "POST", path, form={"text": "x"}, headers=rebound)[0] == "403 Forbidden"
    assert request(app, "GET", "/", headers={"HTTP_HOST": "evil.x"})[0] == "403 Forbidden"
