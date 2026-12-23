import httpx

from jobservice import places
from jobservice.filters import FilterConfig, check_remote_region
from jobservice.http import HttpClient
from jobservice.models import SearchFilter
from jobservice.sources import SOURCES
from jobservice.sources import remoteok as rok
from jobservice.sources import weworkremotely as wwr


def run(source_cls, handler):
    with HttpClient(delay=0, retries=1, transport=httpx.MockTransport(handler)) as http:
        return list(source_cls(http).collect(SearchFilter(), set()))


def region_verdict(v):
    row = {"work_mode": v.work_mode, "applicant_location": v.applicant_location}
    return check_remote_region(row, FilterConfig())


# ---- We Work Remotely -----------------------------------------------------------------


def test_wwr_registered_and_on():
    assert SOURCES["weworkremotely"] is wwr.WeWorkRemotely
    assert wwr.WeWorkRemotely.enabled


def test_wwr_countries_strip_flags_and_and():
    text = "🇦🇺 Australia, 🇨🇦 Canada, and 🇺🇸 United States of America"
    assert wwr.countries(text) == ["Australia", "Canada", "United States of America"]
    assert wwr.countries("🇨🇦 Canada and 🇺🇸 United States") == ["Canada", "United States"]
    assert wwr.countries(None) == []


def test_wwr_feed(fixture):
    vs = {v.external_id: v for v in wwr.parse_feed(fixture("weworkremotely_feed.xml").encode())}
    assert len(vs) == 5
    motion = vs["garden3d-motion-designer"]
    assert (motion.company, motion.title, motion.work_mode, motion.market) == (
        "garden3d",
        "Motion Designer",
        "remote",
        "cz",
    )
    assert motion.url == "https://weworkremotely.com/remote-jobs/garden3d-motion-designer"
    assert motion.applicant_location == "Anywhere in the World"
    assert motion.published_at == "2026-12-20T16:23:58+00:00"
    assert motion.description_text and "<" not in motion.description_text
    # The country list is stricter than the region and wins.
    assert vs["code4ai-python-coding-ai-trainer"].applicant_location.startswith("Australia")
    flag = vs["flag-theory-junior-client-accounting-manager"]
    assert flag.applicant_location.endswith("countries incl. CZ")


def test_wwr_region_filter(fixture):
    vs = {v.external_id: v for v in wwr.parse_feed(fixture("weworkremotely_feed.xml").encode())}
    open_to_cz = {k for k, v in vs.items() if region_verdict(v) is None}
    assert open_to_cz == {
        "garden3d-motion-designer",
        "flag-theory-junior-client-accounting-manager",
        "cloudera-identity-and-access-analyst-iam",
    }
    assert places.open_to_czechia("Europe Only")


def test_wwr_collect_makes_one_request(fixture):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, text=fixture("weworkremotely_feed.xml"))

    assert len(run(wwr.WeWorkRemotely, handler)) == 5
    assert calls == ["/remote-jobs.rss"]


# ---- Remote OK ------------------------------------------------------------------------


def test_remoteok_registered_and_on():
    assert SOURCES["remoteok"] is rok.RemoteOk
    assert rok.RemoteOk.enabled


def test_remoteok_fix_text():
    assert rok.fix_text("Syneos HealthÂ® isnâ€™t") == "Syneos Health® isn’t"
    assert rok.fix_text("Praha – Café") == "Praha – Café"  # already right: untouched
    assert rok.fix_text(None) is None


def test_remoteok_api(fixture):
    import json

    vs = {v.external_id: v for v in rok.parse_api(json.loads(fixture("remoteok_api.json")))}
    assert set(vs) == {"1139336", "1139308", "1139244", "1139300"}  # the terms item is dropped
    europe = vs["1139308"]
    assert (europe.title, europe.company, europe.applicant_location) == (
        "Assistant General Counsel",
        "Thomson Reuters",
        "Europe",
    )
    assert europe.url.startswith("https://remoteok.com/remote-jobs/")
    assert "Â" not in europe.description_html and "people-focused\xa0" in europe.description_html
    assert (europe.work_mode, europe.market, europe.salary_min) == ("remote", "cz", None)
    paid = vs["1139300"]
    assert (paid.salary_min, paid.salary_max, paid.salary_currency, paid.salary_period) == (
        122570,
        170000,
        "USD",
        "year",
    )
    assert vs["1139244"].applicant_location is None
    assert paid.published_at == "2026-12-20T02:00:08+00:00"
    open_to_cz = {k for k, v in vs.items() if region_verdict(v) is None}
    assert open_to_cz == {"1139308", "1139244"}


def test_remoteok_collect_makes_one_request(fixture):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, text=fixture("remoteok_api.json"))

    assert len(run(rok.RemoteOk, handler)) == 4
    assert calls == ["/api"]
