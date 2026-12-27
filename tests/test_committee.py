"""Unit tests for gpw-nyse-komitet screener and Gmail plugin report sender."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import screener
import send_gmail


@pytest.fixture(scope="module")
def exclusions() -> dict:
    return json.loads((ROOT_DIR / "config" / "exclusions.json").read_text(encoding="utf-8"))


def test_china_adr_and_vie_exclusions(exclusions: dict) -> None:
    blocked, reason = screener.check_china_hk_vie_exclusion("BABA", {"country": "Cayman Islands"}, exclusions)
    assert blocked and "hard_blocklist" in (reason or "")

    blocked, reason = screener.check_china_hk_vie_exclusion(
        "XYZ",
        {
            "country": "Cayman Islands",
            "longBusinessSummary": "The company operates through a variable interest entity in Shanghai.",
        },
        exclusions,
    )
    assert blocked and "vie_haven" in (reason or "")

    blocked, _ = screener.check_china_hk_vie_exclusion(
        "PKO.WA",
        {"country": "Poland", "city": "Warsaw", "longBusinessSummary": "Retail and corporate banking in Poland."},
        exclusions,
    )
    assert not blocked


def test_early_biotech_exclusion(exclusions: dict) -> None:
    blocked, reason = screener.check_early_biotech_exclusion(
        "USA",
        {
            "industry": "Biotechnology",
            "sector": "Healthcare",
            "totalRevenue": 0,
            "longBusinessSummary": "A clinical-stage biotechnology company developing phase 1 drug candidates.",
        },
        exclusions,
    )
    assert blocked and "biotech_low_or_no_revenue" in (reason or "")

    blocked, _ = screener.check_early_biotech_exclusion(
        "USA",
        {
            "industry": "Biotechnology",
            "sector": "Healthcare",
            "totalRevenue": 12_000_000_000,
            "netIncomeToCommon": 3_000_000_000,
            "freeCashflow": 3_500_000_000,
            "longBusinessSummary": "Commercial biopharmaceutical company with approved therapies worldwide.",
        },
        exclusions,
    )
    assert not blocked


def test_dividend_yield_resolution() -> None:
    assert screener.resolve_dividend_yield_pct({"dividendRate": 5.0, "dividendYield": 5.0}, 100.0) == 5.0
    assert screener.resolve_dividend_yield_pct({"trailingAnnualDividendYield": 0.045}, 100.0) == 4.5
    assert screener.resolve_dividend_yield_pct({"dividendYield": 4.8}, 100.0) == 4.8
    assert screener.resolve_dividend_yield_pct({"dividendYield": 80.0}, 100.0) is None


def test_evaluate_value_path_gpw_and_usa() -> None:
    gpw_info = {
        "trailingPE": 10.5,
        "trailingEps": 4.2,
        "dividendRate": 3.0,
        "fiftyTwoWeekLow": 48.0,
        "revenueGrowth": 0.04,
    }
    res = screener.evaluate_value_path("GPW", gpw_info, price=50.0, change_30d_pct=-6.0)
    assert res is not None
    assert res["dividend_yield_pct"] == 6.0
    assert any("spadek_30d" in s for s in res["value_signals"])

    low_div = dict(gpw_info, dividendRate=1.5)
    assert screener.evaluate_value_path("GPW", low_div, price=50.0, change_30d_pct=-6.0) is None
    assert screener.evaluate_value_path("GPW", gpw_info, price=70.0, change_30d_pct=5.0) is None


def test_evaluate_growth_path() -> None:
    good_growth = {
        "revenueGrowth": 0.25,
        "earningsGrowth": 0.30,
        "freeCashflow": 500_000_000,
        "pegRatio": 1.25,
        "debtToEquity": 45.0,
    }
    res = screener.evaluate_growth_path(good_growth)
    assert res is not None
    assert res["debt_to_equity"] == 0.45
    assert res["peg"] == 1.25

    high_debt = dict(good_growth, debtToEquity=120.0)
    assert screener.evaluate_growth_path(high_debt) is None

    high_peg = dict(good_growth, pegRatio=2.3)
    assert screener.evaluate_growth_path(high_peg) is None


def test_select_top_candidates_balanced() -> None:
    pool = [
        {"ticker": "A.WA", "market_bucket": "GPW", "matched_paths": ["Value"], "score": 70},
        {"ticker": "B.WA", "market_bucket": "GPW", "matched_paths": ["Growth"], "score": 68},
        {"ticker": "AAA", "market_bucket": "USA", "matched_paths": ["Value"], "score": 85},
        {"ticker": "BBB", "market_bucket": "USA", "matched_paths": ["Growth"], "score": 90},
        {"ticker": "CCC", "market_bucket": "USA", "matched_paths": ["Growth"], "score": 88},
        {"ticker": "DDD", "market_bucket": "USA", "matched_paths": ["Growth"], "score": 87},
    ]
    selected = screener.select_top_candidates(pool, max_candidates=5)
    tickers = {c["ticker"] for c in selected}
    assert len(selected) == 5
    assert {"A.WA", "B.WA", "AAA", "BBB", "CCC"} == tickers


def test_send_gmail_subject_html_and_cli_invocation() -> None:
    sample_md = (
        "# Raport\n\n"
        "| Ticker | Werdykt |\n|---|---|\n"
        "| **MU** | **PRZECHODZI** |\n"
        "| **NVDA** | **PRZECHODZI** |\n"
        "| **LYB** | Odrzucono |\n"
    )
    subj = send_gmail.derive_subject(Path("raporty/2026-12-27.md"), sample_md)
    assert subj == "[Komitet GPW+NYSE] 2026-12-27 — 2 okazje (>=7.5/10)"

    html = send_gmail.render_report_html(sample_md)
    assert "border-collapse:collapse" in html
    assert "#dcfce7" in html  # green badge for PRZECHODZI

    mock_sendas = MagicMock(
        returncode=0,
        stdout=json.dumps([{"isPrimary": True, "sendAsEmail": "investor@gmail.com"}]),
        stderr="",
    )
    with patch("send_gmail.subprocess.run", return_value=mock_sendas):
        assert send_gmail.detect_connected_gmail() == "investor@gmail.com"

    mock_send = MagicMock(returncode=0, stdout="Sent message id: abc123", stderr="")
    with patch("send_gmail.subprocess.run", return_value=mock_send) as mock_run:
        ok, detail = send_gmail.send_via_gmail_cli("investor@gmail.com", subj, html)
        assert ok
        assert "abc123" in detail
        called_cmd = mock_run.call_args[0][0]
        assert called_cmd[:3] == ["gmail", "mutate", "send"]
        assert "--html" in called_cmd
        assert "--body-file" in called_cmd
