"""QA defect fixes: untrusted values must not crash scoring or reach internal hosts."""
import pytest

from app.services.sourcing import _ai_score_to_100
from app.utils.net import is_public_http_url


# ── AI score (0-10 from the model) ───────────────────────────────────────────

@pytest.mark.parametrize("raw,expected", [
    (7, 70.0),
    (7.5, 75.0),
    ("8", 80.0),
    (0, 0.0),
    (10, 100.0),
])
def test_valid_ai_scores_scale_to_100(raw, expected):
    assert _ai_score_to_100(raw) == expected


@pytest.mark.parametrize("raw,expected", [(15, 100.0), (-3, 0.0), (1000, 100.0)])
def test_out_of_range_ai_scores_are_clamped(raw, expected):
    assert _ai_score_to_100(raw) == expected


@pytest.mark.parametrize("raw", ["high", None, "", [], {}, True, float("nan")])
def test_unusable_ai_scores_are_ignored(raw):
    assert _ai_score_to_100(raw) is None


# ── URL import must only reach public web addresses ──────────────────────────

@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/",
    "http://localhost/admin",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/",
    "http://192.168.1.1/",
    "http://[::1]/",
    "http://0.0.0.0/",
    "file:///C:/Windows/win.ini",
    "ftp://example.com/x",
    "",
    "not a url",
])
def test_internal_or_non_http_urls_are_refused(url):
    assert is_public_http_url(url) is False


def test_public_ip_url_is_allowed():
    assert is_public_http_url("https://8.8.8.8/profile") is True


async def test_url_import_never_fetches_an_internal_address(monkeypatch):
    import app.adapters.smart_scrape as smart_scrape

    def _no_network(*args, **kwargs):
        raise AssertionError("an HTTP client was created for an internal URL")

    monkeypatch.setattr(smart_scrape.httpx, "AsyncClient", _no_network)
    assert await smart_scrape.fetch_and_extract("http://127.0.0.1:8000/api/v1/users") is None
