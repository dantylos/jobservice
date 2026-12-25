"""One broken search page must not cost the rest of a source."""

import httpx
import pytest

from jobservice.http import HttpClient
from jobservice.models import SearchFilter
from jobservice.sources.jenprace import JenPrace
from jobservice.sources.jobscz import JobsCz
from jobservice.sources.startupjobs import StartupJobs


def _collect(source, handler, keywords):
    with HttpClient(delay=0, retries=1, transport=httpx.MockTransport(handler)) as http:
        flt = SearchFilter(keywords=keywords, city=None, max_pages=1, include_remote=False)
        return list(source(http).collect(flt, skip_detail=set()))


def test_jobscz_goes_on_with_the_next_keyword(fixture):
    def handler(request):
        if "broken" in str(request.url):
            return httpx.Response(500)
        if request.url.path.startswith("/prace/"):
            return httpx.Response(200, text=fixture("jobscz_search.html"))
        return httpx.Response(200, text=fixture("jobscz_detail_body.html"))

    assert len(_collect(JobsCz, handler, ["broken", "ai"])) == 2


def test_startupjobs_goes_on_with_the_next_keyword(fixture):
    def handler(request):
        if b"broken" in request.content:
            return httpx.Response(500)
        if request.url.path.endswith("/search-offers"):
            return httpx.Response(200, text=fixture("startupjobs_search.json"))
        return httpx.Response(200, text=fixture("startupjobs_offer.json"))

    assert _collect(StartupJobs, handler, ["broken", "ai"])


def test_jenprace_goes_on_with_the_next_keyword(fixture, monkeypatch):
    monkeypatch.delenv("JOBS_JENPRACE_KEYWORDS", raising=False)

    def handler(request):
        if request.url.path.endswith(".json"):
            return httpx.Response(200, json={"results": []})
        if "broken" in str(request.url):
            return httpx.Response(500)
        if request.url.path.startswith("/nabidky"):
            return httpx.Response(200, text=fixture("jenprace_search.html"))
        return httpx.Response(200, text=fixture("jenprace_detail.html"))

    assert _collect(JenPrace, handler, ["broken", "ai"])


def test_a_site_that_is_down_still_stops_the_source():
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(500)

    with pytest.raises(httpx.HTTPStatusError):
        _collect(JobsCz, handler, ["a", "b", "c", "d", "e"])
    assert len(requests) == 3
