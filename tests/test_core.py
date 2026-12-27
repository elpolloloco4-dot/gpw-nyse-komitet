"""Core engineering test suite (`tests/test_core.py`) for v6 architecture:
1. JSON -> SQLite (WAL) migration and komitet.db CRUD roundtrips
2. GPW Stooq CSV provider, automatic yfinance fallback, and daily SQLite price_cache
3. Pydantic v2 schemas (`schemas.py`) + Fact-Checker in `decision_engine.py` (exit code 2)
4. Execution monitoring (`monitor.py`), `[BŁĄD SYSTEMU]` alert dispatch, and weekly Dead Man's Switch
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from pydantic import ValidationError

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import data_provider
import db
import decision_engine
import migrate_json_to_sqlite
import monitor
import regime_detector
from schemas import JudgeInput, Scenario, VetoChecks


# ---------------------------------------------------------------------------
# 1. Migration JSON -> SQLite WAL & komitet.db CRUD
# ---------------------------------------------------------------------------
def test_sqlite_migration_wal_and_crud_roundtrips(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)

    # Seed legacy JSON files
    (data_dir / "market_regime.json").write_text(
        json.dumps(
            {
                "date": "2026-12-27",
                "generated_at_utc": "2026-12-27T07:30:00+00:00",
                "regime_us": "RISK_ON",
                "regime_gpw": "NEUTRAL",
                "global_regime": "NEUTRAL",
                "report_header": "Reżim GPW: NEUTRAL | Reżim USA: RISK_ON | VIX: 16.50 | US10Y: 4.80% (+10.0 pb/30d)",
                "classification": {"USA": {"score": 95}, "GPW": {"score": 72}},
                "metrics": {
                    "sp500": {"close": 7430.93, "sma200": 7391.33},
                    "gpw": {"ticker": "WIG.WA", "close": 157630.48, "sma200": 150000.0},
                    "vix": {"current": 16.5},
                    "us10y": {"yield_pct": 4.8, "change_30d_bps": 10.0},
                },
                "decision_params": {
                    "USA": regime_detector.get_decision_params("RISK_ON"),
                    "GPW": regime_detector.get_decision_params("NEUTRAL"),
                },
            }
        ),
        encoding="utf-8",
    )
    (data_dir / "candidates.json").write_text(
        json.dumps(
            [
                {
                    "ticker": "MUR.WA",
                    "name": "Murapol S.A.",
                    "market": "GPW",
                    "path": "Value",
                    "currency": "PLN",
                    "price": 38.5,
                    "change_30d_pct": -6.2,
                    "pe_trailing": 7.4,
                    "dividend_yield_pct": 8.5,
                    "score": 82.0,
                    "earnings_guard": {"guard_triggered": False, "status": "CLEAR"},
                }
            ]
        ),
        encoding="utf-8",
    )
    (data_dir / "post_earnings_queue.json").write_text(
        json.dumps(
            [
                {
                    "ticker": "NVDA",
                    "market": "NASDAQ",
                    "path": "Growth",
                    "earnings_date": "2027-02-24",
                    "recheck_after_date": "2027-02-25",
                    "deferred_at": "2027-02-20",
                    "reason": "Raport za 3 dni robocze",
                    "status": "deferred_before_earnings",
                }
            ]
        ),
        encoding="utf-8",
    )
    (data_dir / "history.json").write_text(
        json.dumps(
            [
                {
                    "date": "2026-12-27",
                    "ticker": "MU",
                    "name": "Micron Technology",
                    "market": "NASDAQ",
                    "path": "Growth",
                    "price": 760.19,
                    "currency": "USD",
                    "score": 7.8,
                    "verdict": "PRZECHODZI",
                    "reason": "Silny Q1 FY27",
                }
            ]
        ),
        encoding="utf-8",
    )
    (data_dir / "paper_portfolio.json").write_text(
        json.dumps(
            [
                {
                    "id": "2026-12-27_MU",
                    "ticker": "MU",
                    "rynek": "NASDAQ",
                    "typ": "Growth",
                    "waluta": "USD",
                    "data_wejscia": "2026-12-27",
                    "cena_wejscia": 760.19,
                    "ocena_komitetu": 7.8,
                    "teza_skrot": "Backlog 172 mld USD",
                    "glowne_ryzyko": "Insider selling",
                    "benchmark_ticker": "^GSPC",
                    "benchmark_cena_wejscia": 7430.93,
                    "status": "active",
                }
            ]
        ),
        encoding="utf-8",
    )
    (data_dir / "thesis_monitor.json").write_text(
        json.dumps(
            {
                "generated_at_warsaw": "2026-12-27 17:00 CET",
                "positions": [
                    {
                        "ticker": "MU",
                        "name": "Micron Technology",
                        "market": "USA",
                        "source": "paper_portfolio",
                        "thesis": "Backlog 172 mld USD",
                        "current_price": 760.19,
                        "pnl_since_entry_pct": 0.0,
                        "status": "INTACT",
                        "fresh_earnings_within_14d": False,
                        "red_flags": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    db_path = data_dir / "komitet.db"
    summary = migrate_json_to_sqlite.migrate_all(data_dir=data_dir, db_path=db_path, archive=True)

    assert db_path.exists()
    assert summary["migrated_counts"]["market_regimes"] == 1
    assert summary["migrated_counts"]["candidates"] == 1
    assert summary["migrated_counts"]["post_earnings_queue"] == 1
    assert summary["migrated_counts"]["decisions_history"] == 1
    assert summary["migrated_counts"]["paper_portfolio"] == 1
    assert summary["migrated_counts"]["thesis_reviews"] == 1

    # Verify WAL journal mode is active
    conn = sqlite3.connect(str(db_path))
    mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    conn.close()
    assert str(mode).lower() == "wal"

    # Verify old JSON files moved to archive_json/
    archive_dir = data_dir / "archive_json"
    assert (archive_dir / "paper_portfolio.json").exists()
    assert (archive_dir / "history.json").exists()
    assert not (data_dir / "paper_portfolio.json").exists()

    # Verify reads and --dump-today markdown formatter
    reg = db.get_latest_market_regime(db_path=db_path)
    assert reg is not None and reg["regime_gpw"] == "NEUTRAL" and reg["regime_us"] == "RISK_ON"
    cand = db.get_candidate_by_ticker("MUR.WA", db_path=db_path)
    assert cand is not None and cand["price"] == 38.5 and cand["currency"] == "PLN"
    pf = db.list_portfolio_positions(db_path=db_path)
    assert len(pf) == 1 and pf[0]["id"] == "2026-12-27_MU"

    dump = db.dump_today_data(section="all", as_of_date="2026-12-27", db_path=db_path)
    md = db.format_dump_markdown(dump)
    assert "MUR.WA" in md and "2026-12-27_MU" in md and "Reżim GPW: NEUTRAL" in md


# ---------------------------------------------------------------------------
# 2. Data Provider: Stooq GPW CSV, yfinance fallback, and SQLite price_cache
# ---------------------------------------------------------------------------
def _make_stooq_csv(days: int = 230, start_price: float = 35.0) -> str:
    dates = pd.bdate_range(end="2026-12-23", periods=days)
    lines = ["Data,Otwarcie,Najwyzszy,Najnizszy,Zamkniecie,Wolumen"]
    for i, dt in enumerate(dates):
        p = start_price + (i * 0.05)
        lines.append(f"{dt.strftime('%Y-%m-%d')},{p:.2f},{p + 0.5:.2f},{p - 0.5:.2f},{p:.2f},125000")
    return "\n".join(lines) + "\n"


def test_data_provider_stooq_gpw_and_daily_cache(tmp_path: Path) -> None:
    assert data_provider.map_gpw_to_stooq("MUR.WA") == "mur"
    assert data_provider.map_gpw_to_stooq("WIG.WA") == "wig"
    assert data_provider.map_gpw_to_stooq("ALR.WA") == "alr"

    db_path = tmp_path / "cache.db"
    csv_text = _make_stooq_csv(days=230, start_price=30.0)
    mock_resp = MagicMock(status_code=200, text=csv_text)

    with patch.object(data_provider.requests, "get", return_value=mock_resp) as mock_get:
        # 1st call: fetches from Stooq and caches in SQLite price_cache
        res1 = data_provider.get_ohlcv("MUR.WA", period_days=250, use_cache=True, db_path=db_path, min_rows=200)
        assert res1 is not None
        assert res1["source"] == "stooq"
        assert res1["currency"] == "PLN"
        assert res1["row_count"] == 230
        assert res1["sma200"] is not None
        assert mock_get.call_count == 1
        assert "s=mur&i=d" in mock_get.call_args[0][0]

        # 2nd call same day with use_cache=True: hits SQLite price_cache (0 extra HTTP calls!)
        res2 = data_provider.get_ohlcv("MUR.WA", period_days=250, use_cache=True, db_path=db_path, min_rows=200)
        assert res2 is not None and res2["latest_close"] == res1["latest_close"]
        assert mock_get.call_count == 1

        # Latest price also reuses today's cached OHLCV (still 0 extra HTTP calls)
        lp = data_provider.get_latest_price("MUR.WA", use_cache=True, db_path=db_path)
        assert lp is not None and lp["price"] == res1["latest_close"] and lp["currency"] == "PLN"
        assert mock_get.call_count == 1

        # 3rd call with use_cache=False (--no-cache): bypasses cache and re-fetches Stooq
        res3 = data_provider.get_ohlcv("MUR.WA", period_days=250, use_cache=False, db_path=db_path, min_rows=200)
        assert res3 is not None and mock_get.call_count == 2


def test_data_provider_stooq_html_fallback_to_yfinance(tmp_path: Path) -> None:
    db_path = tmp_path / "fallback.db"
    html_gate = MagicMock(status_code=200, text="<!DOCTYPE html><html><body>Verify JS</body></html>")

    idx = pd.bdate_range(end="2026-12-23", periods=30)
    fake_df = pd.DataFrame(
        {"Open": 100.0, "High": 102.0, "Low": 99.0, "Close": [100.0 + i * 0.5 for i in range(30)], "Volume": 50000},
        index=idx,
    )
    fake_tk = MagicMock()
    fake_tk.history.return_value = fake_df

    with (
        patch.object(data_provider.requests, "get", return_value=html_gate),
        patch.object(data_provider.yf, "Ticker", return_value=fake_tk),
    ):
        res = data_provider.get_ohlcv("ALR.WA", period_days=30, use_cache=True, db_path=db_path, min_rows=5)
        assert res is not None
        assert res["source"] == "yfinance_fallback"
        assert res["currency"] == "PLN"
        assert res["latest_close"] == pytest.approx(114.5, abs=0.01)


# ---------------------------------------------------------------------------
# 3. Pydantic v2 Validation & Fact-Checker (exit code 2)
# ---------------------------------------------------------------------------
def test_pydantic_schemas_reject_invalid_probabilities_ordering_and_currency() -> None:
    # A. Invalid probability sum (0.95 != 1.0)
    with pytest.raises(ValidationError, match="Suma prawdopodobieństw"):
        JudgeInput(
            ticker="MUR.WA",
            market="GPW",
            stock_type="Value",
            currency="PLN",
            reported_price=40.0,
            bull=Scenario(return_pct=35.0, probability=0.25),
            base=Scenario(return_pct=15.0, probability=0.50),
            bear=Scenario(return_pct=-12.0, probability=0.20),
        )

    # B. Non-negative bear return
    with pytest.raises(ValidationError, match="bear.return_pct < 0"):
        JudgeInput(
            ticker="MUR.WA",
            market="GPW",
            stock_type="Value",
            currency="PLN",
            reported_price=40.0,
            bull=Scenario(return_pct=35.0, probability=0.25),
            base=Scenario(return_pct=15.0, probability=0.50),
            bear=Scenario(return_pct=2.0, probability=0.25),
        )

    # C. Broken scenario ordering (bull <= base)
    with pytest.raises(ValidationError, match="kolejność zwrotów"):
        JudgeInput(
            ticker="MUR.WA",
            market="GPW",
            stock_type="Value",
            currency="PLN",
            reported_price=40.0,
            bull=Scenario(return_pct=10.0, probability=0.25),
            base=Scenario(return_pct=15.0, probability=0.50),
            bear=Scenario(return_pct=-12.0, probability=0.25),
        )

    # D. Wrong currency: USD for GPW stock
    with pytest.raises(ValidationError, match="Niezgodna waluta"):
        JudgeInput(
            ticker="MUR.WA",
            market="GPW",
            stock_type="Value",
            currency="USD",
            reported_price=40.0,
            bull=Scenario(return_pct=35.0, probability=0.25),
            base=Scenario(return_pct=15.0, probability=0.50),
            bear=Scenario(return_pct=-12.0, probability=0.25),
        )


def test_decision_engine_fact_checker_exit_code_2_and_valid_pass(tmp_path: Path) -> None:
    db_path = tmp_path / "factcheck.db"
    db.init_db(db_path)
    db.save_market_regime(
        {
            "date": "2026-12-27",
            "regime_us": "RISK_ON",
            "regime_gpw": "RISK_ON",
            "global_regime": "RISK_ON",
            "report_header": "Reżim GPW: RISK_ON | Reżim USA: RISK_ON | VIX: 14.82 | US10Y: 5.03%",
            "decision_params": {
                "USA": regime_detector.get_decision_params("RISK_ON"),
                "GPW": regime_detector.get_decision_params("RISK_ON"),
            },
        },
        db_path=db_path,
    )
    db.save_candidates(
        [
            {
                "ticker": "MUR.WA",
                "name": "Murapol S.A.",
                "market": "GPW",
                "path": "Value",
                "currency": "PLN",
                "price": 40.00,
                "score": 85.0,
                "earnings_guard": {"guard_triggered": False, "status": "CLEAR"},
            }
        ],
        run_date="2026-12-27",
        db_path=db_path,
    )

    def run_cli(payload: dict) -> subprocess.CompletedProcess[str]:
        inp = tmp_path / "input.json"
        inp.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(ROOT_DIR / "decision_engine.py"), "--db", str(db_path), "--input-json", str(inp), "--json"],
            capture_output=True,
            text=True,
            check=False,
        )

    # 1. Wrong probability sum -> exit code 2
    p_bad_prob = run_cli(
        {
            "ticker": "MUR.WA", "market": "GPW", "stock_type": "Value", "currency": "PLN", "reported_price": 40.0,
            "bull": {"return_pct": 40.0, "probability": 0.30},
            "base": {"return_pct": 20.0, "probability": 0.50},
            "bear": {"return_pct": -12.0, "probability": 0.15},
        }
    )
    assert p_bad_prob.returncode == 2
    assert "Suma prawdopodobieństw" in p_bad_prob.stderr

    # 2. Wrong currency (USD for GPW stock) -> exit code 2
    p_bad_curr = run_cli(
        {
            "ticker": "MUR.WA", "market": "GPW", "stock_type": "Value", "currency": "USD", "reported_price": 40.0,
            "bull": {"return_pct": 40.0, "probability": 0.25},
            "base": {"return_pct": 20.0, "probability": 0.50},
            "bear": {"return_pct": -12.0, "probability": 0.25},
        }
    )
    assert p_bad_curr.returncode == 2
    assert "Niezgodna waluta" in p_bad_curr.stderr

    # 3. Price hallucination (> 5% off: 45.00 PLN vs market 40.00 PLN = +12.5%) -> exit code 2
    p_bad_price = run_cli(
        {
            "ticker": "MUR.WA", "market": "GPW", "stock_type": "Value", "currency": "PLN", "reported_price": 45.0,
            "bull": {"return_pct": 40.0, "probability": 0.25},
            "base": {"return_pct": 20.0, "probability": 0.50},
            "bear": {"return_pct": -12.0, "probability": 0.25},
        }
    )
    assert p_bad_price.returncode == 2
    assert "FACT-CHECK BŁĄD CENY" in p_bad_price.stderr

    # 4. Valid price within 5% (41.00 PLN = +2.5% deviation) -> exit code 0 & persisted in decisions_history
    p_ok = run_cli(
        {
            "ticker": "MUR.WA", "market": "GPW", "stock_type": "Value", "currency": "PLN", "reported_price": 41.0,
            "bull": {"return_pct": 40.0, "probability": 0.25},
            "base": {"return_pct": 20.0, "probability": 0.50},
            "bear": {"return_pct": -12.0, "probability": 0.25},
            "veto_checks": {"forensic_clean": True, "lessons_learned_ok": True},
        }
    )
    assert p_ok.returncode == 0, p_ok.stderr
    out = json.loads(p_ok.stdout)
    assert out["status"] == "APPROVED"
    assert out["fact_check"]["passed"] is True
    assert out["fact_check"]["price_deviation_pct"] == pytest.approx(2.5, abs=0.05)

    saved = db.get_decisions_for_ticker("MUR.WA", db_path=db_path)
    assert len(saved) == 1 and saved[0]["verdict"] == "APPROVED"


# ---------------------------------------------------------------------------
# 4. Monitor: Exception Capture, [BŁĄD SYSTEMU] Alert & Dead Man's Switch
# ---------------------------------------------------------------------------
def test_monitor_catches_exception_logs_run_and_dispatches_alert(tmp_path: Path) -> None:
    db_path = tmp_path / "mon.db"
    db.init_db(db_path)
    sent_alerts: list[tuple[str, str]] = []

    def mock_sender(subject: str, body_md: str) -> tuple[bool, str]:
        sent_alerts.append((subject, body_md))
        return True, "MOCK_SENT"

    # A. Decorator captures intentional exception
    @monitor.track_run("broken_screener.py", db_path=db_path, alert_sender=mock_sender, reraise=True)
    def explode() -> None:
        raise RuntimeError("Symulowana awaria Yahoo API")

    with pytest.raises(RuntimeError, match="Symulowana awaria"):
        explode()

    assert len(sent_alerts) == 1
    subj, body = sent_alerts[0]
    assert subj == "[BŁĄD SYSTEMU] broken_screener.py"
    assert "RuntimeError" in body
    assert "Symulowana awaria Yahoo API" in body

    runs = db.get_system_runs(db_path=db_path)
    assert len(runs) == 1
    assert runs[0]["script_name"] == "broken_screener.py"
    assert runs[0]["status"] == "ERROR"
    assert runs[0]["error_type"] == "RuntimeError"
    assert len((runs[0]["traceback_tail"] or "").splitlines()) <= 5

    # B. Subprocess wrapper (--run) captures crashing script & alerts
    crash_script = tmp_path / "crash_job.py"
    crash_script.write_text("raise ValueError('Uszkodzony plik wejściowy')\n", encoding="utf-8")
    rc = monitor.run_monitored_script(str(crash_script), db_path=db_path, alert_sender=mock_sender)
    assert rc != 0
    assert len(sent_alerts) == 2
    assert sent_alerts[1][0] == "[BŁĄD SYSTEMU] crash_job.py"
    assert "ValueError" in sent_alerts[1][1]


def test_monitor_weekly_health_report_dead_mans_switch(tmp_path: Path) -> None:
    db_path = tmp_path / "health.db"
    db.init_db(db_path)
    db.save_market_regime(
        {
            "date": "2026-12-25",
            "regime_us": "RISK_ON",
            "regime_gpw": "NEUTRAL",
            "global_regime": "NEUTRAL",
            "metrics": {"vix": {"current": 17.2}, "us10y": {"yield_pct": 4.95}},
        },
        db_path=db_path,
    )

    # Seed 5 consecutive business days (Mon 2026-12-21 .. Fri 2026-12-25) with OK runs
    for d in ("2026-12-21", "2026-12-22", "2026-12-23", "2026-12-24", "2026-12-25"):
        db.log_system_run(
            script_name="screener.py",
            started_at_utc=f"{d}T06:30:00+00:00",
            finished_at_utc=f"{d}T06:31:15+00:00",
            duration_sec=75.0,
            status="OK",
            processed_count=120,
            run_date=d,
            db_path=db_path,
        )

    sent: list[tuple[str, str]] = []
    report, ok, _ = monitor.send_health_report(
        as_of_date="2026-12-25",
        db_path=db_path,
        alert_sender=lambda s, b: (sent.append((s, b)) or (True, "OK")),
    )
    assert ok is True
    assert len(report["lines"]) <= 5
    assert report["ok_count"] == 5
    assert report["error_count"] == 0
    assert report["missing_days"] == []
    assert "bez przerw (5/5 dni roboczych" in report["text"]
    assert "GPW: NEUTRAL | USA: RISK_ON" in report["text"]
    assert len(sent) == 1 and "Raport Zdrowia Systemu" in sent[0][0]
