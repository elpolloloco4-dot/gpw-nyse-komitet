"""Unit tests for gpw-nyse-komitet (screener, enrichment, macro, history, Gmail sender)."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import decision_engine
import earnings_guard
import enrichment
import history_manager
import macro_context
import paper_portfolio
import regime_detector
import screener
import send_gmail
import thesis_monitor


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


def test_peer_comparison_discount_and_margin() -> None:
    cand = {
        "ticker": "NVDA",
        "market_bucket": "USA",
        "sector": "Technology",
        "industry": "Semiconductors",
        "market_cap_mln": 3_400_000,
        "pe_trailing": 15.0,
        "pe_forward": 9.0,
        "operating_margin_pct": 62.0,
    }
    peers = [
        {"ticker": "AMD", "name": "AMD", "market_bucket": "USA", "sector": "Technology", "industry": "Semiconductors", "market_cap_mln": 250_000, "pe_trailing": 30.0, "pe_forward": 22.0, "operating_margin_pct": 25.0, "revenue_growth_yoy_pct": 20.0},
        {"ticker": "AVGO", "name": "Broadcom", "market_bucket": "USA", "sector": "Technology", "industry": "Semiconductors", "market_cap_mln": 1_000_000, "pe_trailing": 35.0, "pe_forward": 24.0, "operating_margin_pct": 40.0, "revenue_growth_yoy_pct": 28.0},
        {"ticker": "QCOM", "name": "Qualcomm", "market_bucket": "USA", "sector": "Technology", "industry": "Semiconductors", "market_cap_mln": 180_000, "pe_trailing": 20.0, "pe_forward": 16.0, "operating_margin_pct": 30.0, "revenue_growth_yoy_pct": 12.0},
    ]
    res = enrichment.build_peer_comparison(cand, peers)
    assert res["scope"] == "industry:Semiconductors"
    assert res["peer_median_pe_trailing"] == 30.0
    assert res["pe_vs_peers_pct"] == -50.0
    assert res["operating_margin_spread_pp"] == 32.0
    assert len(res["closest_peers"]) == 3


def test_forensic_balance_sheet_red_flags() -> None:
    cf = pd.DataFrame(
        {
            "2026": [400.0, 200.0, -300.0, 150.0],
            "2025": [700.0, 450.0, -250.0, 100.0],
        },
        index=["Operating Cash Flow", "Free Cash Flow", "Cash Dividends Paid", "Stock Based Compensation"],
    )
    inc = pd.DataFrame(
        {
            "2026": [800.0, 110.0],
            "2025": [600.0, 100.0],
        },
        index=["Net Income", "Diluted Average Shares"],
    )
    bs = pd.DataFrame(
        {
            "2026": [600.0, 1200.0, 300.0],
            "2025": [200.0, 1000.0, 500.0],
        },
        index=["Current Debt And Capital Lease Obligation", "Total Debt", "Cash And Cash Equivalents"],
    )
    res = enrichment.compute_forensic_checks(
        MagicMock(),
        info={"totalRevenue": 2000.0},
        cashflow=cf,
        balance_sheet=bs,
        income_stmt=inc,
    )
    assert res["status"] == "RED_FLAG"
    assert res["ocf_to_net_income_ratio"] == 0.5
    assert res["ni_growing_while_ocf_falling"] is True
    assert res["fcf_payout_ratio_pct"] == 150.0
    assert res["share_dilution_yoy_pct"] == 10.0
    assert res["sbc_to_ocf_pct"] == 37.5
    assert res["current_debt_to_cash_ratio"] == 2.0
    assert len(res["red_flags"]) >= 4


def test_us_smart_money_and_score_adjustments() -> None:
    mock_tk = MagicMock()
    recent_date = datetime.now(timezone.utc)
    mock_tk.insider_transactions = pd.DataFrame(
        [
            {"Start Date": recent_date, "Text": "Sale at price 150", "Transaction": "Sale", "Value": 3_500_000, "Shares": 23000, "Insider": "Jane CEO", "Position": "CEO"},
        ]
    )
    sm = enrichment.fetch_us_smart_money(
        mock_tk,
        info={"shortPercentOfFloat": 0.125, "shortRatio": 4.2, "heldPercentInsiders": 0.03, "heldPercentInstitutions": 0.72},
    )
    assert sm["short_percent_of_float"] == 12.5
    assert any(f.startswith("high_short_interest") for f in sm["flags"])
    assert any(f.startswith("heavy_insider_selling_90d") for f in sm["flags"])

    adjusted = screener.apply_enrichment_score_adjustments(
        {
            "ticker": "TEST",
            "score": 80.0,
            "smart_money": sm,
            "peer_comparison": {"pe_vs_peers_pct": -25.0},
            "analyst_revisions": {"signal": "positive_revisions"},
            "forensic_check": {"status": "RED_FLAG"},
        }
    )
    # 80 - 3.0 (selling) - 2.5 (short) + 3.0 (peer discount) + 3.0 (rev up) - 3.0 (forensic) = 77.5
    assert adjusted["score"] == 77.5
    assert len(adjusted["score_adjustments"]) == 5


def test_macro_sector_implications() -> None:
    signals = macro_context.derive_sector_implications(
        {
            "us10y": {"last": 5.02, "change_30d_bps": 25.0},
            "eurpln": {"last": 4.25, "change_30d_pct": -2.1},
            "usdpln": {"last": 3.95, "change_30d_pct": -1.8},
            "brent": {"last": 88.0, "change_30d_pct": 10.5},
            "copper": {"last": 5.50, "change_30d_pct": 6.2},
            "vix": {"last": 14.8},
        }
    )
    joined = " ".join(signals)
    assert "REIT" in joined
    assert "eksporterów GPW" in joined
    assert "KGHM" in joined
    assert "risk-on" in joined


def test_history_manager_upsert_lookup_and_report_parse(tmp_path: Path) -> None:
    hist_file = tmp_path / "history.json"
    history_manager.upsert_record(
        {
            "date": "2026-12-10",
            "ticker": "ALR.WA",
            "name": "Alior Bank",
            "market": "GPW",
            "path": "Value",
            "price": 135.0,
            "currency": "PLN",
            "score": 6.5,
            "verdict": "Odrzucono",
            "reason": "Zbyt wysoka wycena przed korektą",
        },
        path=hist_file,
    )
    ctx = history_manager.get_ticker_history_context("ALR.WA", current_price=121.5, path=hist_file)
    assert ctx is not None
    assert ctx["last_score"] == 6.5
    assert ctx["price_change_since_last_review_pct"] == -10.0

    # Parse actual 2026-12-27 report (schema & completeness check)
    parsed = history_manager.parse_report_verdicts(ROOT_DIR / "raporty" / "2026-12-27.md")
    assert len(parsed) == 5
    for rec in parsed:
        assert rec["date"] == "2026-12-27"
        assert rec["ticker"]
        assert rec["score"] is not None
        assert rec["verdict"] in ("PRZECHODZI", "Odrzucono")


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

    audit_subj = send_gmail.derive_subject(Path("raporty/audyt-2026-12.md"), "# Audyt miesięczny")
    assert audit_subj == "[Komitet GPW+NYSE] Audyt Miesięczny 2026-12 (Paper Portfolio)"

    html = send_gmail.render_report_html(sample_md)
    assert "border-collapse:collapse" in html
    assert "#dcfce7" in html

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


def test_paper_portfolio_add_and_14d_duplicate_guard(tmp_path: Path) -> None:
    pf_path = tmp_path / "paper_portfolio.json"

    def fake_price(sym: str, **_kw: object) -> tuple[float | None, str | None]:
        prices = {
            "ALR.WA": (124.0, "PLN"),
            "WIG.WA": (157630.48, "PLN"),
            "MU": (760.19, "USD"),
            "^GSPC": (7430.93, "USD"),
        }
        return prices.get(sym, (None, None))

    with patch("paper_portfolio.fetch_current_price", side_effect=fake_price):
        st1, e1 = paper_portfolio.add_position(
            "ALR.WA", "GPW", "Value", 7.8, "Dyskonto P/E i dywidenda 7.2%", "Ryzyko PZU",
            entry_date_str="2026-12-01", portfolio_path=pf_path,
        )
        assert st1 == "added" and e1 is not None
        assert e1["benchmark_ticker"] == "WIG.WA"
        assert e1["status"] == "active"

        # Duplicate within 14 days must be skipped
        st_dup, _ = paper_portfolio.add_position(
            "ALR.WA", "GPW", "Value", 8.0, "Druga próba", "Ryzyko",
            entry_date_str="2026-12-10", portfolio_path=pf_path,
        )
        assert st_dup == "duplicate"

        # Same ticker >= 14 days later is allowed
        st_later, e_later = paper_portfolio.add_position(
            "ALR.WA", "GPW", "Value", 8.1, "Po 15 dniach", "Ryzyko",
            entry_date_str="2026-12-16", portfolio_path=pf_path,
        )
        assert st_later == "added" and e_later is not None

        # US stock uses ^GSPC
        st_us, e_us = paper_portfolio.add_position(
            "MU", "NASDAQ", "Growth", 7.8, "Rekord Q1 FY27", "Cykl 2028",
            entry_date_str="2026-12-27", portfolio_path=pf_path,
        )
        assert st_us == "added" and e_us is not None
        assert e_us["benchmark_ticker"] == "^GSPC"


def test_paper_portfolio_evaluate_milestones_alpha_and_mark_audited(tmp_path: Path) -> None:
    pf_path = tmp_path / "paper_portfolio.json"
    due_path = tmp_path / "audit_due.json"

    initial = [
        {
            "id": "2026-10-01_TEST",
            "ticker": "TEST",
            "rynek": "NYSE",
            "typ": "Value",
            "waluta": "USD",
            "data_wejscia": "2026-10-01",
            "cena_wejscia": 100.0,
            "ocena_komitetu": 7.9,
            "teza_skrot": "Tanie Value",
            "glowne_ryzyko": "Dług",
            "benchmark_ticker": "^GSPC",
            "benchmark_cena_wejscia": 5000.0,
            "return_30d": None,
            "return_90d": None,
            "return_180d": None,
            "alpha_vs_benchmark": None,
            "milestones": {},
            "status": "active",
        }
    ]
    paper_portfolio.save_json_list(initial, pf_path)

    # Day 29 -> nothing due yet
    with patch("paper_portfolio.fetch_current_price", side_effect=lambda s, **_kw: (92.0, "USD") if s == "TEST" else (5100.0, "USD")):
        due_29 = paper_portfolio.evaluate_portfolio(as_of_str="2026-10-30", portfolio_path=pf_path, audit_due_path=due_path)
        assert due_29 == []

        # Day 35 -> 30d due: stock -8.0%, bench +2.0%, Alpha = -10.0 p.p. -> requires_post_mortem=True
        due_35 = paper_portfolio.evaluate_portfolio(as_of_str="2026-11-05", portfolio_path=pf_path, audit_due_path=due_path)
        assert len(due_35) == 1
        assert due_35[0]["milestone"] == "30d"
        assert due_35[0]["stock_return_pct"] == -8.0
        assert due_35[0]["benchmark_return_pct"] == 2.0
        assert due_35[0]["alpha_vs_benchmark"] == -10.0
        assert due_35[0]["requires_post_mortem"] is True

    # Mark 30d audited -> status becomes audited_30d and audit_due cleared
    assert paper_portfolio.mark_audited("2026-10-01_TEST", "30d", portfolio_path=pf_path, audit_due_path=due_path)
    pf_after = paper_portfolio.load_json_list(pf_path)
    assert pf_after[0]["status"] == "audited_30d"
    assert paper_portfolio.load_json_list(due_path) == []

    # Day 95 -> 90d due; stock rebounds to 120 (+20%), bench 5500 (+10%) -> Alpha +10.0 p.p.
    with patch("paper_portfolio.fetch_current_price", side_effect=lambda s, **_kw: (120.0, "USD") if s == "TEST" else (5500.0, "USD")):
        due_95 = paper_portfolio.evaluate_portfolio(as_of_str="2027-01-04", portfolio_path=pf_path, audit_due_path=due_path)
        assert len(due_95) == 1
        assert due_95[0]["milestone"] == "90d"
        assert due_95[0]["alpha_vs_benchmark"] == 10.0
        assert due_95[0]["strong_outperformer"] is True

    assert paper_portfolio.mark_audited("2026-10-01_TEST", "90d", portfolio_path=pf_path, audit_due_path=due_path)
    assert paper_portfolio.load_json_list(pf_path)[0]["status"] == "audited_90d"

    # Day 185 -> 180d due -> mark closed
    with patch("paper_portfolio.fetch_current_price", side_effect=lambda s, **_kw: (125.0, "USD") if s == "TEST" else (5600.0, "USD")):
        due_185 = paper_portfolio.evaluate_portfolio(as_of_str="2027-04-04", portfolio_path=pf_path, audit_due_path=due_path)
        assert len(due_185) == 1
        assert due_185[0]["milestone"] == "180d"
    assert paper_portfolio.mark_audited("2026-10-01_TEST", "180d", portfolio_path=pf_path, audit_due_path=due_path)
    assert paper_portfolio.load_json_list(pf_path)[0]["status"] == "closed"


def test_earnings_guard_business_days_and_queue(tmp_path: Path) -> None:
    q_path = tmp_path / "post_earnings_queue.json"
    # Mon 2027-01-25 -> Fri 2027-01-29 is 4 business days (< 5) -> HOLD!
    # Next business day after Fri 2027-01-29 is Mon 2027-02-01.
    res_hold = earnings_guard.evaluate_earnings_guard(
        tk=None,
        today=date(2027, 1, 25),
        calendar_override={"Earnings Date": [date(2027, 1, 29)]},
    )
    assert res_hold["guard_triggered"] is True
    assert res_hold["status"] == "HOLD_BEFORE_EARNINGS"
    assert res_hold["business_days_until_earnings"] == 4
    assert res_hold["recheck_after_date"] == "2027-02-01"

    # Mon 2027-01-18 -> Fri 2027-01-29 is 9 business days (>= 5) -> CLEAR
    res_clear = earnings_guard.evaluate_earnings_guard(
        tk=None,
        today=date(2027, 1, 18),
        calendar_override={"Earnings Date": [date(2027, 1, 29)]},
    )
    assert res_clear["guard_triggered"] is False
    assert res_clear["status"] == "CLEAR"
    assert res_clear["business_days_until_earnings"] == 9

    # Defer -> not due on 2027-01-29 -> due on 2027-02-01 -> resolve
    earnings_guard.defer_ticker(
        "LYB", "NYSE", "Value", "2027-01-29", "Raport za 4 dni robocze",
        deferred_date_str="2027-01-25", queue_path=q_path,
    )
    assert earnings_guard.get_due_rechecks(as_of_str="2027-01-29", queue_path=q_path) == []
    due = earnings_guard.get_due_rechecks(as_of_str="2027-02-01", queue_path=q_path)
    assert len(due) == 1 and due[0]["ticker"] == "LYB"
    assert earnings_guard.resolve_ticker("LYB", verdict="PRZECHODZI (7.9/10)", queue_path=q_path)
    assert earnings_guard.get_due_rechecks(as_of_str="2027-02-02", queue_path=q_path) == []


def test_thesis_monitor_broken_thesis_triggers_and_watchlist(tmp_path: Path) -> None:
    # 1. 3 consecutive quarters of declining gross margin (latest col first: 31% < 34% < 37% < 40%)
    q_inc = pd.DataFrame(
        {
            "Q4": [1000.0, 310.0, 150.0],
            "Q3": [1000.0, 340.0, 160.0],
            "Q2": [1000.0, 370.0, 155.0],
            "Q1": [1000.0, 400.0, 170.0],
        },
        index=["Total Revenue", "Gross Profit", "Operating Income"],
    )
    m_res = thesis_monitor.check_quarterly_margin_erosion(q_inc)
    assert m_res["gross_margin_decline_3q"] is True
    assert m_res["operating_margin_decline_3q"] is False
    assert m_res["triggered"] is True

    # 2. Sudden QoQ debt spike (+40%)
    q_bs = pd.DataFrame({"Q4": [1400.0], "Q3": [1000.0]}, index=["Total Debt"])
    d_res = thesis_monitor.check_debt_spike(q_bs, info={"sector": "Industrials", "debtToEquity": 180.0})
    assert d_res["triggered"] is True
    assert d_res["debt_qoq_change_pct"] == 40.0
    assert len(d_res["flags"]) == 2

    # 3. Dividend cut (-49.6%)
    divs = pd.Series(
        [1.37, 1.37, 1.37, 1.37, 0.69],
        index=pd.to_datetime(["2025-03-01", "2025-06-01", "2025-09-01", "2025-12-01", "2026-03-01"]),
    )
    div_res = thesis_monitor.check_dividend_cut(divs)
    assert div_res["dividend_cut_detected"] is True
    assert div_res["change_pct"] == -49.6

    # 4. set_watchlist_thesis + load_monitored_positions merge
    wl_path = tmp_path / "watchlist.json"
    wl_path.write_text(json.dumps({"gpw": [{"ticker": "PKO.WA", "name": "PKO BP"}], "usa": []}), encoding="utf-8")
    pf_path = tmp_path / "paper_portfolio.json"
    pf_path.write_text(
        json.dumps([{"id": "2026-12-27_MU", "ticker": "MU", "rynek": "NASDAQ", "teza_skrot": "HBM boom", "glowne_ryzyko": "CapEx", "status": "active"}]),
        encoding="utf-8",
    )
    assert thesis_monitor.set_watchlist_thesis("PKO.WA", "Dywidenda >6% i stabilne ROE", ["cięcie dywidendy"], watchlist_path=wl_path)
    monitored = thesis_monitor.load_monitored_positions(watchlist_path=wl_path, portfolio_path=pf_path)
    assert {m["ticker"] for m in monitored} == {"PKO.WA", "MU"}


def test_send_gmail_broken_thesis_and_held_badges() -> None:
    md = (
        "# Raport\n\n"
        "**ZŁAMANA TEZA — ROZWAŻ WYJŚCIE**\n\n"
        "| Ticker | Werdykt |\n|---|---|\n"
        "| **NVDA** | Wstrzymane przed wynikami |\n"
    )
    subj = send_gmail.derive_subject(Path("raporty/2026-12-27.md"), md)
    assert subj.startswith("🚨 ZŁAMANA TEZA |")
    assert "1 wstrzymane przed wynikami" in subj

    html = send_gmail.render_report_html(md)
    assert "#fee2e2" in html  # red broken-thesis badge
    assert "#fef3c7" in html  # amber earnings-guard badge


def test_regime_detector_classification_and_metrics() -> None:
    idx = pd.bdate_range(end="2026-12-24", periods=260)

    # 1. Bullish uptrend -> RISK_ON
    bull_series = pd.Series([100.0 + i * 0.25 for i in range(260)], index=idx)
    bull_m = regime_detector.compute_index_metrics(bull_series, "^GSPC", "S&P 500")
    assert bull_m["above_sma200"] is True
    assert bull_m["drawdown_52w_pct"] == 0.0

    res_on = regime_detector.classify_market_regime(bull_m, vix_current=14.8, us10y_change_30d_bps=12.0)
    assert res_on["regime"] == "RISK_ON"
    assert res_on["score"] == 100

    # 2. Above SMA200 but elevated VIX (18-25) -> NEUTRAL
    res_neu_vix = regime_detector.classify_market_regime(bull_m, vix_current=21.5, us10y_change_30d_bps=10.0)
    assert res_neu_vix["regime"] == "NEUTRAL"

    # 3. Above SMA200, low VIX, but US10Y spike >= +40 bps -> NEUTRAL
    res_neu_rates = regime_detector.classify_market_regime(bull_m, vix_current=15.0, us10y_change_30d_bps=45.0)
    assert res_neu_rates["regime"] == "NEUTRAL"

    # 4. Below SMA200 + (VIX > 25 OR drawdown <= -10%) -> RISK_OFF
    bear_vals = [150.0] * 220 + [150.0 - i * 0.8 for i in range(40)]
    bear_series = pd.Series(bear_vals, index=idx)
    bear_m = regime_detector.compute_index_metrics(bear_series, "ETFBW20TR.WA", "GPW")
    assert bear_m["above_sma200"] is False
    assert bear_m["drawdown_52w_pct"] <= -10.0

    res_off = regime_detector.classify_market_regime(bear_m, vix_current=20.0, us10y_change_30d_bps=5.0)
    assert res_off["regime"] == "RISK_OFF"

    # US10Y 30d bps calculation (jump occurred 15 business days / ~21 calendar days ago)
    tnx_vals = [4.50] * 245 + [4.95] * 15
    tnx_m = regime_detector.compute_us10y_metrics(pd.Series(tnx_vals, index=idx))
    assert tnx_m["yield_pct"] == 4.95
    assert tnx_m["change_30d_bps"] == pytest.approx(45.0, abs=0.5)


def test_decision_engine_three_regimes_growth_and_value(tmp_path: Path) -> None:
    regime_file = tmp_path / "market_regime.json"

    def write_regime(reg_us: str, reg_gpw: str) -> None:
        regime_file.write_text(
            json.dumps(
                {
                    "date": "2026-12-27",
                    "regime_us": reg_us,
                    "regime_gpw": reg_gpw,
                    "global_regime": reg_us,
                    "report_header": f"Reżim GPW: {reg_gpw} | Reżim USA: {reg_us} | VIX: 19.00 | US10Y: 4.50%",
                    "decision_params": {
                        "USA": regime_detector.get_decision_params(reg_us),
                        "GPW": regime_detector.get_decision_params(reg_gpw),
                    },
                }
            ),
            encoding="utf-8",
        )

    db_p = tmp_path / "test_dec.db"

    # Same Growth stock (MU): bull=+42%, base=+18%, bear=-14% -> EV=+16.0%, Asymmetry=1.86
    # RISK_ON (EV>=12%, Asym>=1.8): APPROVED (cap 5.0%)
    write_regime("RISK_ON", "NEUTRAL")
    r_on = decision_engine.evaluate_decision(
        ticker="MU", market="NASDAQ", stock_type="Growth",
        bull_upside_pct=42, base_upside_pct=18, bear_downside_pct=-14,
        regime_file=regime_file, db_path=db_p, skip_fact_check=True,
    )
    assert r_on["active_regime"] == "RISK_ON"
    assert r_on["status"] == "APPROVED"
    assert r_on["sizing"]["recommended_position_pct"] == 5.0

    # NEUTRAL (EV>=15%, Asym>=2.0): REJECTED_THRESHOLDS because Asymmetry=1.86 < 2.0
    write_regime("NEUTRAL", "RISK_ON")
    r_neu = decision_engine.evaluate_decision(
        ticker="MU", market="NASDAQ", stock_type="Growth",
        bull_upside_pct=42, base_upside_pct=18, bear_downside_pct=-14,
        regime_file=regime_file, db_path=db_p, skip_fact_check=True,
    )
    assert r_neu["active_regime"] == "NEUTRAL"
    assert r_neu["status"] == "REJECTED_THRESHOLDS"
    assert r_neu["sizing"]["recommended_position_pct"] == 0.0

    # RISK_OFF: Growth stock MUST be hard-rejected with REGIME_BLOCK_GROWTH even with huge EV
    write_regime("RISK_OFF", "RISK_OFF")
    r_off_growth = decision_engine.evaluate_decision(
        ticker="MU", market="NASDAQ", stock_type="Growth",
        bull_upside_pct=80, base_upside_pct=40, bear_downside_pct=-12,
        regime_file=regime_file, db_path=db_p, skip_fact_check=True,
    )
    assert r_off_growth["active_regime"] == "RISK_OFF"
    assert r_off_growth["status"] == "REGIME_BLOCK_GROWTH"
    assert r_off_growth["sizing"]["recommended_position_pct"] == 0.0

    # RISK_OFF: GPW Value stock with EV>=20%, Asym>=2.5 and clean Veto Matrix -> APPROVED (cap 2.5%)
    r_off_val = decision_engine.evaluate_decision(
        ticker="ALR.WA", market="GPW", stock_type="Value",
        bull_upside_pct=45, base_upside_pct=25, bear_downside_pct=-12,
        regime_file=regime_file, db_path=db_p, skip_fact_check=True,
    )
    assert r_off_val["regime_market_bucket"] == "GPW"
    assert r_off_val["active_regime"] == "RISK_OFF"
    assert r_off_val["metrics"]["ev_pct"] >= 20.0
    assert r_off_val["metrics"]["asymmetry"] >= 2.5
    assert r_off_val["status"] == "APPROVED"
    assert r_off_val["sizing"]["recommended_position_pct"] == 2.5

    # RISK_OFF Value stock failing Veto Matrix -> VETO_REJECTED
    r_veto = decision_engine.evaluate_decision(
        ticker="ALR.WA", market="GPW", stock_type="Value",
        bull_upside_pct=45, base_upside_pct=25, bear_downside_pct=-12,
        regime_file=regime_file, db_path=db_p, skip_fact_check=True,
        veto_flags=["Dywidenda wypłacana z długu (FCF Payout > 150%)"],
    )
    assert r_veto["status"] == "VETO_REJECTED"
    assert r_veto["sizing"]["recommended_position_pct"] == 0.0


def test_decision_engine_stdout_and_gmail_regime_badges(tmp_path: Path) -> None:
    res = decision_engine.evaluate_decision(
        ticker="PKO.WA", market="GPW", stock_type="Value",
        bull_upside_pct=35, base_upside_pct=18, bear_downside_pct=-10,
        override_regime="NEUTRAL", db_path=tmp_path / "test_out.db", skip_fact_check=True,
    )
    out = decision_engine.format_stdout_summary(res)
    assert "NEUTRAL" in out
    assert "EV >= 15.0%" in out
    assert "Asymetria >= 2.0" in out
    assert "cap 3.5%" in out

    md = (
        "# Raport\n\n"
        "> Reżim GPW: NEUTRAL | Reżim USA: RISK_OFF | VIX: 26.4 | US10Y: 4.90%\n\n"
        "| Ticker | Werdykt |\n|---|---|\n"
        "| **NVDA** | REGIME_BLOCK_GROWTH |\n"
    )
    html = send_gmail.render_report_html(md)
    assert "REGIME_BLOCK_GROWTH" in html and "#fee2e2" in html
    assert "#fef3c7" in html  # NEUTRAL amber badge



