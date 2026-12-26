import httpx

from jobservice import places
from jobservice.http import HttpClient
from jobservice.models import SearchFilter
from jobservice.sources import SOURCES
from jobservice.sources import nofluffjobs as nfj


def run(source_cls, handler, skip=frozenset()):
    with HttpClient(delay=0, retries=1, transport=httpx.MockTransport(handler)) as http:
        return list(source_cls(http).collect(SearchFilter(), set(skip)))


def test_registered():
    assert "nofluffjobs" in SOURCES


# ---- NoFluffJobs ----------------------------------------------------------------------


def test_nofluffjobs_feed(fixture):
    vs = {v.external_id: v for v in nfj.parse_feed(fixture("nofluffjobs_feed.xml").encode())}
    trainee = vs["trainee-data-engineer-vertex-recruitments-remote-1"]
    assert (trainee.title, trainee.company, trainee.work_mode) == (
        "Trainee Data Engineer",
        "Vertex Recruitments",
        "remote",
    )
    prague = vs["finance-transformation-consultant-gbs-team-deloitte-prague"]
    assert (prague.city, prague.work_mode, prague.company) == ("Praha", None, "Deloitte")
    assert "&amp;" not in vs[next(k for k in vs if "sii-polska" in k)].title
    assert not nfj.wanted(vs["senior-database-administrator-meniga-warszawa"].url)
    assert nfj.wanted("https://nofluffjobs.com/job/qa-firm-kyiv")


def test_nofluffjobs_collect_opens_only_prague_remote_not_senior(fixture):
    opened = []

    def handler(request):
        if request.url.path == "/rss":
            return httpx.Response(200, text=fixture("nofluffjobs_feed.xml"))
        opened.append(request.url.path)
        return httpx.Response(200, text=fixture("nofluffjobs_detail.html"))

    got = run(
        nfj.NoFluffJobs,
        handler,
        skip={"finance-transformation-consultant-gbs-team-deloitte-prague"},
    )
    assert opened == ["/job/trainee-data-engineer-vertex-recruitments-remote-1"]
    (v,) = got
    assert (v.seniority, v.work_mode, v.market) == ("junior", "remote", "cz")
    assert v.applicant_location.endswith("countries incl. CZ")
    assert v.description_text.startswith("Szukamy pasjonatów")


def test_salary_helper_defaults():
    assert places.salary({}) == (None, None, None, None)
    assert places.salary({"baseSalary": {"currency": "PLN", "value": {"maxValue": 9000}}}) == (
        None,
        9000,
        "PLN",
        "year",
    )


def test_source_stops_after_failures_in_a_row(fixture):
    opened = []

    def handler(request):
        if request.url.path == "/rss":
            return httpx.Response(200, text=fixture("nofluffjobs_feed.xml"))
        opened.append(request.url.path)
        return httpx.Response(403)

    class Strict(nfj.NoFluffJobs):
        max_failures = 1

    assert run(Strict, handler) == []
    assert len(opened) == 1  # the second page is left for the next run


def test_slow_site_asks_for_a_longer_pause():
    assert nfj.NoFluffJobs.request_delay >= 3


def test_sources_on_by_default():
    enabled = {n for n, cls in SOURCES.items() if cls.enabled}
    assert enabled == {
        "jobscz",
        "startupjobs",
        "jenprace",
        "dou",
        "djinni",
        "nofluffjobs",
        "weworkremotely",
        "remoteok",
    }
