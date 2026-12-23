"""The headers handed to Chromium have to be Chrome's.

browserforge relaxes constraints it cannot meet, browser included. With a version
window its dataset had moved past, it silently returned Firefox headers, and
Chromium refuses to send `Te: trailers`: the page load failed.
"""

import pytest

from app.core import constants

SAMPLES = 300


def _lower(headers: dict) -> dict:
    return {name.lower(): value for name, value in headers.items()}


def test_headers_always_describe_chrome():
    for _ in range(SAMPLES):
        headers = _lower(constants.get_browser_headers())
        user_agent = headers["user-agent"]
        assert "Chrome/" in user_agent, user_agent
        assert "Edg/" not in user_agent, user_agent
        assert "Mobile" not in user_agent, user_agent
        assert "te" not in headers


@pytest.mark.skipif(not constants._HAS_BROWSERFORGE, reason="browserforge not installed")
def test_falls_back_when_the_dataset_has_no_chrome(monkeypatch):
    """Never another browser: a fixed Chrome user agent instead."""

    def no_match(self, **kwargs):
        raise ValueError("No headers based on this input can be generated.")

    monkeypatch.setattr(constants.HeaderGenerator, "generate", no_match)

    headers = constants.get_browser_headers()
    assert headers["User-Agent"] in constants._FALLBACK_USER_AGENTS
    assert list(headers) == ["User-Agent"]
