from datetime import date
from urllib.parse import parse_qs

import httpx

from jobservice.http import HttpClient
from jobservice.models import SearchFilter
from jobservice.sources import SOURCES
from jobservice.sources import jenprace as jp

TODAY = date(2026, 12, 19)


def test_registered():
    assert SOURCES["jenprace"] is jp.JenPrace


def test_search_url():
    assert jp.search_url("AI Engineer", 267, 1) == (
        "https://www.jenprace.cz/nabidky?subjects%5B%5D=AI+Engineer&locations%5B%5D=267"
    )
    assert jp.search_url("p1729", None, 2).endswith("?subjects%5B%5D=p1729&page=2")


def test_profession_and_location_lookup():
    professions = [
        {"id": "c576", "text": "AI Engineer"},  # a company, not a profession
        {"id": "p1730", "text": "AI Solutions Architect"},
        {"id": "p1729", "text": "AI Engineer"},
        {"id": "p1162", "text": "Náborář / Náborářka"},
    ]
    assert jp.profession_id("ai engineer", professions) == "p1729"
    assert jp.profession_id("Náborář", professions) == "p1162"
    assert jp.profession_id("AI", professions) is None  # only exact names
    cities = [{"id": 735813, "text": "Stodůlky, Praha"}, {"id": 267, "text": "Praha"}]
    assert jp.location_id("praha", cities) == 267
    assert jp.location_id("Brno", cities) is None


def test_parse_search_drops_adverts_and_padding(fixture):
    cards, has_next = jp.parse_search(fixture("jenprace_search.html"), 1)
    assert [c.id for c in cards] == ["uwsdjz", "unfang"]
    first, second = cards
    assert (first.title, first.company, first.city) == (
        "Senior AI Engineer",
        "Example AI s.r.o.",
        "Praha",
    )
    assert first.url == "https://www.jenprace.cz/nabidka/uwsdjz/senior-ai-engineer"
    assert (first.salary_min, first.salary_max) == (80000, 120000)
    assert second.city == "Holešovice, Praha"
    # The page link below the padding does not lead to more real results.
    assert has_next is False


def test_parse_search_next_page_without_padding(fixture):
    html = fixture("jenprace_search.html").replace(jp._PADDING, "")
    _, has_next = jp.parse_search(html, 1)
    assert has_next is True


def test_card_dates():
    assert jp.card_date("dnešní", TODAY) == "2026-12-19"
    assert jp.card_date("včerejší", TODAY) == "2026-12-18"
    assert jp.card_date("Zveřejněno: 16.\xa0prosince", TODAY) == "2026-12-16"
    assert jp.card_date(None, TODAY) is None


def _run(handler, skip=frozenset(), flt=None):
    with HttpClient(delay=0, retries=1, transport=httpx.MockTransport(handler)) as http:
        source = jp.JenPrace(http, today=TODAY)
        return list(source.collect(flt or SearchFilter(keywords=["AI Engineer"], city="Praha"),
                                   set(skip)))  # fmt: skip


def test_collect(fixture, monkeypatch):
    monkeypatch.delenv("JOBS_JENPRACE_KEYWORDS", raising=False)
    searches, details = [], []

    def handler(request):
        path, query = request.url.path, parse_qs(request.url.query.decode())
        if path == "/data-locations.json":
            return httpx.Response(200, json={"results": [{"id": 267, "text": "Praha"}]})
        if path == "/data-professions.json":
            assert query["t"] == ["j"]
            return httpx.Response(200, json={"results": [{"id": "p1729", "text": "AI Engineer"}]})
        if path == "/nabidky":
            searches.append(query)
            return httpx.Response(200, text=fixture("jenprace_search.html"))
        details.append(path)
        return httpx.Response(200, text=fixture("jenprace_detail.html"))

    got = _run(handler, skip={"unfang"})
    assert searches == [{"subjects[]": ["p1729"], "locations[]": ["267"]}]
    assert details == ["/nabidka/uwsdjz/senior-ai-engineer"]  # "unfang" is already stored
    ai, robo = got
    assert (ai.source, ai.external_id, ai.market) == ("jenprace", "uwsdjz", "cz")
    assert ai.company == "Example AI Czech s.r.o."
    assert ai.description_text.startswith("• Zkušenosti s LLM a RAG;")
    assert ai.published_at == "2026-12-18"
    assert (ai.salary_min, ai.salary_max, ai.salary_currency, ai.salary_period) == (
        90000,
        110000,
        "CZK",
        "month",
    )
    assert (robo.description_text, robo.published_at) == (None, "2026-12-16")


def test_collect_free_text_and_own_keywords(fixture, monkeypatch):
    monkeypatch.setenv("JOBS_JENPRACE_KEYWORDS", "Recruiter, HR")
    searches = []

    def handler(request):
        path, query = request.url.path, parse_qs(request.url.query.decode())
        if path.startswith("/data-"):
            return httpx.Response(200, json={"results": []})
        if path == "/nabidky":
            searches.append(query)
            return httpx.Response(200, text="<html><body>nic</body></html>")
        raise AssertionError(path)

    assert _run(handler, flt=SearchFilter(keywords=["python"], city=None)) == []
    assert searches == [{"subjects[]": ["Recruiter"]}, {"subjects[]": ["HR"]}]


def test_collect_stops_after_repeated_detail_failures(fixture, monkeypatch):
    monkeypatch.delenv("JOBS_JENPRACE_KEYWORDS", raising=False)
    many = fixture("jenprace_search.html").split('<div class="text-center">')[0]
    cards = "".join(
        f'<article id="id{i}" data-cy="offer-slug-x" data-ii="{i}"><a data-cy="offer-link-label" '
        f'href="https://www.jenprace.cz/nabidka/id{i}/x"><span class="offer-link">Job {i}</span>'
        "</a></article>"
        for i in range(1, 6)
    )
    details = []

    def handler(request):
        path = request.url.path
        if path.startswith("/data-"):
            return httpx.Response(200, json={"results": []})
        if path == "/nabidky":
            return httpx.Response(200, text=many + cards)
        details.append(path)
        return httpx.Response(403)

    got = _run(handler, flt=SearchFilter(keywords=["x"], city=None))
    assert len(details) == jp.JenPrace.max_failures
    assert len(got) == jp.JenPrace.max_failures - 1
