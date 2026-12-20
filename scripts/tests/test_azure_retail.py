"""scripts/utils/azure_retail.py: complete results or an exception, never a partial list."""
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "extras"))

from scripts.extras import fetch_ai, fetch_databases, fetch_storage  # noqa: E402
from scripts.utils import azure_retail, http_client  # noqa: E402


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body = status, body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)

    def json(self):
        return self._body


class Session:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    slept = []
    monkeypatch.setattr(http_client.time, "sleep", slept.append)
    return slept


PAGE_1 = Resp(200, {"Items": [{"n": 1}], "NextPageLink": "https://prices.azure.com/next"})
PAGE_2 = Resp(200, {"Items": [{"n": 2}], "NextPageLink": None})


def test_rate_limited_page_is_retried_until_the_result_is_complete(waits):
    s = Session(PAGE_1, Resp(429), Resp(429), PAGE_2)
    assert azure_retail.fetch_all("x eq 'y'", s) == [{"n": 1}, {"n": 2}]
    assert s.calls[0][1]["$filter"] == "x eq 'y'"
    assert s.calls[-1] == ("https://prices.azure.com/next", None)
    assert len(waits) == 2


def test_failed_page_raises_instead_of_returning_a_partial_list(waits):
    with pytest.raises(requests.HTTPError):
        azure_retail.fetch_all("x eq 'y'", Session(PAGE_1, Resp(429)))
    assert sum(waits) > 60  # outlasts the API's 60 s rate-limit window


@pytest.mark.parametrize("fetch", [
    fetch_storage.fetch_azure_storage,
    lambda: fetch_databases.fetch_azure_databases({"postgres", "mysql"}),
    fetch_ai.fetch_azure_openai,
])
def test_fetchers_propagate_the_failure(monkeypatch, fetch):
    def fail(*_a, **_k):
        raise requests.HTTPError("429")

    monkeypatch.setattr(azure_retail, "fetch_all", fail)
    with pytest.raises(requests.HTTPError):
        fetch()
