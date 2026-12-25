import logging
from collections.abc import Iterator
from typing import Protocol

from jobservice.models import SearchFilter, Vacancy

log = logging.getLogger(__name__)


class Source(Protocol):
    name: str

    def collect(self, flt: SearchFilter, skip_detail: set[str]) -> Iterator[Vacancy]:
        """Yield vacancies matching the filter.

        `skip_detail` holds external ids whose description is already stored;
        for those the detail page is not fetched and description/date stay None.
        """
        ...


class SearchGuard:
    """`with guard:` around one search page. A failed page is logged and only that search is
    given up (`guard.failed`); `max_failures` in a row mean the site is down, so the error is
    raised and the whole source stops until the next run."""

    def __init__(self, name: str, max_failures: int = 3) -> None:
        self.name = name
        self.max_failures = max_failures
        self.failures = 0
        self.failed = False

    def __enter__(self) -> "SearchGuard":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.failed = exc is not None
        if exc is None:
            self.failures = 0
            return False
        self.failures += 1
        if not isinstance(exc, Exception) or self.failures >= self.max_failures:
            return False
        log.warning("%s: search page failed, going on with the next search: %s", self.name, exc)
        return True
