"""Outlet rule: any Nigerian outlet (known list, *.ng, official) minus a blocklist."""

from __future__ import annotations

import pytest

from promise_monitor.config import NewsSourcesConfig, Outlet, load_app_config
from promise_monitor.domain.urls import allowed_outlet, outlet_reject_reason
from tests.conftest import REPO_ROOT

SRC = NewsSourcesConfig(
    outlets=(
        Outlet(domain="punchng.com", name="Punch"),
        Outlet(domain="reuters.com", name="Reuters"),
    ),
    official_suffixes=("gov.ng",),
    nigerian_suffixes=("ng",),
    blocked=("fakenews.ng", "satire.com"),
)


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("https://punchng.com/x", "Punch"),
        ("https://news.punchng.com/x", "Punch"),
        ("https://reuters.com/world/africa/x", "Reuters"),
        ("https://statehouse.gov.ng/x", "Official (statehouse.gov.ng)"),
        ("https://dailypost.ng/x", "Nigerian site (dailypost.ng)"),
        ("https://kano.example.com.ng/x", "Nigerian site (kano.example.com.ng)"),
    ],
)
def test_accepted_outlets(url: str, name: str) -> None:
    assert allowed_outlet(url, SRC) == name
    assert outlet_reject_reason(url, SRC) is None


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("https://fakenews.ng/x", "outlet_blocked"),
        ("https://www.fakenews.ng/x", "outlet_blocked"),
        ("https://sub.satire.com/x", "outlet_blocked"),
        ("https://notpunchng.com/x", "outlet_not_nigerian"),
        ("https://randomblog.com/x", "outlet_not_nigerian"),
        ("https://example.ngo/x", "outlet_not_nigerian"),
    ],
)
def test_rejected_outlets(url: str, reason: str) -> None:
    assert allowed_outlet(url, SRC) is None
    assert outlet_reject_reason(url, SRC) == reason


def test_block_beats_known_outlet() -> None:
    src = SRC.model_copy(update={"blocked": ("punchng.com",)})
    assert outlet_reject_reason("https://punchng.com/x", src) == "outlet_blocked"


def test_shipped_config_covers_nigerian_outlets_off_ng() -> None:
    s = load_app_config(REPO_ROOT / "config").news_sources
    assert "ng" in s.nigerian_suffixes
    for url in (
        "https://saharareporters.com/x",
        "https://www.legit.ng/x",
        "https://sunnewsonline.com/x",
        "https://peoplesgazette.com/x",
    ):
        assert allowed_outlet(url, s), url


@pytest.mark.parametrize(
    "url", ["https://x.ng:99999/a", "https://evil.com\\.ng/a", "https://ex ample.ng/a"]
)
def test_malformed_urls_normalize_to_none(url: str) -> None:
    from promise_monitor.domain.urls import normalize_url

    assert normalize_url(url) is None
