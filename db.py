#!/usr/bin/env python3
"""Centralized SQLite (WAL mode) persistence layer for gpw-nyse-komitet.

Manages `data/komitet.db` with 8 core tables:
  1. market_regimes       - daily USA & GPW market regime history (SMA200, VIX, US10Y)
  2. candidates           - screener.py daily candidates + enriched metrics
  3. post_earnings_queue  - Earnings Guard deferred queue (< 5 business days before report)
  4. decisions_history    - committee verdicts & decision_engine.py quantitative records
  5. paper_portfolio      - virtual paper-trading positions & 30/90/180d alpha milestones
  6. thesis_reviews       - Sell-Side Monitor (Strażnik Tezy) review snapshots
  7. price_cache          - daily cache for Stooq/yfinance OHLCV, prices, fundamentals, macro
  8. system_runs          - monitor.py execution audit logs & failure tracebacks

CLI usage:
    python db.py --init
    python db.py --dump-today [--section all|regime|macro|thesis|candidates|queue|decisions|portfolio|runs] [--format md|json]
    python db.py --dump-audit-due
    python db.py --stats
    python db.py --checkpoint
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_DB_PATH = ROOT_DIR / "data" / "komitet.db"

CORE_TABLES = (
    "market_regimes",
    "candidates",
    "post_earnings_queue",
    "decisions_history",
    "paper_portfolio",
    "thesis_reviews",
    "price_cache",
    "system_runs",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS market_regimes (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    date                 TEXT NOT NULL UNIQUE,
    generated_at_utc     TEXT NOT NULL,
    regime_us            TEXT NOT NULL,
    regime_gpw           TEXT NOT NULL,
    global_regime        TEXT NOT NULL,
    us_score             INTEGER,
    gpw_score            INTEGER,
    sp500_close          REAL,
    sp500_sma200         REAL,
    gpw_ticker           TEXT,
    gpw_close            REAL,
    gpw_sma200           REAL,
    vix                  REAL,
    us10y_yield          REAL,
    us10y_change_30d_bps REAL,
    report_header        TEXT,
    payload_json         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS candidates (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date                 TEXT NOT NULL,
    ticker                   TEXT NOT NULL,
    name                     TEXT,
    market                   TEXT NOT NULL,
    path                     TEXT NOT NULL,
    currency                 TEXT NOT NULL,
    price                    REAL NOT NULL,
    change_30d_pct           REAL,
    pe_trailing              REAL,
    dividend_yield_pct       REAL,
    score                    REAL,
    earnings_guard_triggered INTEGER DEFAULT 0,
    from_post_earnings_queue INTEGER DEFAULT 0,
    payload_json             TEXT NOT NULL,
    created_at_utc           TEXT NOT NULL,
    UNIQUE(run_date, ticker)
);

CREATE TABLE IF NOT EXISTS post_earnings_queue (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker                TEXT NOT NULL,
    market                TEXT NOT NULL,
    path                  TEXT NOT NULL,
    earnings_date         TEXT NOT NULL,
    recheck_after_date    TEXT NOT NULL,
    deferred_at           TEXT NOT NULL,
    reason                TEXT,
    status                TEXT NOT NULL DEFAULT 'deferred_before_earnings',
    resolved_at           TEXT,
    post_earnings_verdict TEXT,
    UNIQUE(ticker, earnings_date)
);

CREATE TABLE IF NOT EXISTS decisions_history (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    date                     TEXT NOT NULL,
    ticker                   TEXT NOT NULL,
    name                     TEXT,
    market                   TEXT NOT NULL,
    path                     TEXT NOT NULL,
    currency                 TEXT,
    price                    REAL,
    committee_score          REAL,
    active_regime            TEXT,
    ev_pct                   REAL,
    asymmetry                REAL,
    full_kelly_pct           REAL,
    recommended_position_pct REAL,
    veto_passed              INTEGER,
    veto_flags_json          TEXT,
    verdict                  TEXT NOT NULL,
    reason                   TEXT,
    payload_json             TEXT,
    created_at_utc           TEXT NOT NULL,
    UNIQUE(date, ticker)
);

CREATE TABLE IF NOT EXISTS paper_portfolio (
    id                    TEXT PRIMARY KEY,
    ticker                TEXT NOT NULL,
    market                TEXT NOT NULL,
    stock_type            TEXT NOT NULL,
    currency              TEXT NOT NULL,
    entry_date            TEXT NOT NULL,
    entry_price           REAL NOT NULL,
    committee_score       REAL,
    thesis_summary        TEXT,
    main_risk             TEXT,
    benchmark_ticker      TEXT NOT NULL,
    benchmark_entry_price REAL NOT NULL,
    return_30d            REAL,
    return_90d            REAL,
    return_180d           REAL,
    alpha_vs_benchmark    REAL,
    milestones_json       TEXT NOT NULL DEFAULT '{}',
    status                TEXT NOT NULL DEFAULT 'active',
    updated_at_utc        TEXT
);

CREATE TABLE IF NOT EXISTS thesis_reviews (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    review_date         TEXT NOT NULL,
    ticker              TEXT NOT NULL,
    name                TEXT,
    market              TEXT NOT NULL,
    source              TEXT NOT NULL,
    thesis              TEXT,
    current_price       REAL,
    pnl_since_entry_pct REAL,
    status              TEXT NOT NULL,
    fresh_earnings_14d  INTEGER DEFAULT 0,
    red_flags_json      TEXT NOT NULL DEFAULT '[]',
    payload_json        TEXT NOT NULL,
    created_at_utc      TEXT NOT NULL,
    UNIQUE(review_date, ticker)
);

CREATE TABLE IF NOT EXISTS price_cache (
    ticker         TEXT NOT NULL,
    cache_type     TEXT NOT NULL,
    source         TEXT NOT NULL,
    date           TEXT NOT NULL,
    payload_json   TEXT NOT NULL,
    fetched_at_utc TEXT NOT NULL,
    PRIMARY KEY (ticker, cache_type, date)
);

CREATE TABLE IF NOT EXISTS system_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    script_name     TEXT NOT NULL,
    started_at_utc  TEXT NOT NULL,
    finished_at_utc TEXT,
    run_date        TEXT NOT NULL,
    duration_sec    REAL,
    status          TEXT NOT NULL,
    exit_code       INTEGER,
    processed_count INTEGER DEFAULT 0,
    error_type      TEXT,
    error_message   TEXT,
    traceback_tail  TEXT
);

CREATE INDEX IF NOT EXISTS idx_candidates_date ON candidates(run_date);
CREATE INDEX IF NOT EXISTS idx_candidates_ticker ON candidates(ticker);
CREATE INDEX IF NOT EXISTS idx_decisions_ticker_date ON decisions_history(ticker, date DESC);
CREATE INDEX IF NOT EXISTS idx_portfolio_status ON paper_portfolio(status);
CREATE INDEX IF NOT EXISTS idx_thesis_date ON thesis_reviews(review_date);
CREATE INDEX IF NOT EXISTS idx_system_runs_date ON system_runs(run_date DESC);
CREATE INDEX IF NOT EXISTS idx_price_cache_date ON price_cache(date);
"""


def today_warsaw_str() -> str:
    return datetime.now(timezone.utc).astimezone(WARSAW_TZ).strftime("%Y-%m-%d")


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_db_path(db_path: Path | str | None = None) -> Path:
    if db_path is not None:
        return Path(db_path)
    env_path = os.getenv("KOMITET_DB_PATH")
    if env_path:
        return Path(env_path)
    return DEFAULT_DB_PATH


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


@contextmanager
def connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None) -> Path:
    path = resolve_db_path(db_path)
    with connect(path) as conn:
        conn.executescript(SCHEMA_SQL)
    return path


def checkpoint_wal(db_path: Path | str | None = None) -> None:
    path = resolve_db_path(db_path)
    if not path.exists():
        return
    conn = get_connection(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    finally:
        conn.close()


def get_table_stats(db_path: Path | str | None = None) -> dict[str, int]:
    init_db(db_path)
    stats: dict[str, int] = {}
    with connect(db_path) as conn:
        for tbl in CORE_TABLES:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
            stats[tbl] = int(row["cnt"]) if row else 0
    return stats


# ---------------------------------------------------------------------------
# 1. market_regimes
# ---------------------------------------------------------------------------
def save_market_regime(payload: dict[str, Any], db_path: Path | str | None = None) -> None:
    init_db(db_path)
    metrics = payload.get("metrics") or {}
    sp500 = metrics.get("sp500") or {}
    gpw = metrics.get("gpw") or {}
    vix = metrics.get("vix") or {}
    us10y = metrics.get("us10y") or {}
    cls = payload.get("classification") or {}

    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO market_regimes (
                date, generated_at_utc, regime_us, regime_gpw, global_regime,
                us_score, gpw_score, sp500_close, sp500_sma200,
                gpw_ticker, gpw_close, gpw_sma200, vix, us10y_yield,
                us10y_change_30d_bps, report_header, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                generated_at_utc = excluded.generated_at_utc,
                regime_us = excluded.regime_us,
                regime_gpw = excluded.regime_gpw,
                global_regime = excluded.global_regime,
                us_score = excluded.us_score,
                gpw_score = excluded.gpw_score,
                sp500_close = excluded.sp500_close,
                sp500_sma200 = excluded.sp500_sma200,
                gpw_ticker = excluded.gpw_ticker,
                gpw_close = excluded.gpw_close,
                gpw_sma200 = excluded.gpw_sma200,
                vix = excluded.vix,
                us10y_yield = excluded.us10y_yield,
                us10y_change_30d_bps = excluded.us10y_change_30d_bps,
                report_header = excluded.report_header,
                payload_json = excluded.payload_json
            """,
            (
                payload.get("date") or today_warsaw_str(),
                payload.get("generated_at_utc") or now_utc_iso(),
                str(payload["regime_us"]).upper(),
                str(payload["regime_gpw"]).upper(),
                str(payload.get("global_regime") or payload["regime_us"]).upper(),
                (cls.get("USA") or {}).get("score"),
                (cls.get("GPW") or {}).get("score"),
                sp500.get("close"),
                sp500.get("sma200"),
                gpw.get("ticker"),
                gpw.get("close"),
                gpw.get("sma200"),
                vix.get("current"),
                us10y.get("yield_pct"),
                us10y.get("change_30d_bps"),
                payload.get("report_header"),
                json.dumps(payload, ensure_ascii=False),
            ),
        )


def get_latest_market_regime(
    as_of_date: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    init_db(db_path)
    with connect(db_path) as conn:
        if as_of_date:
            row = conn.execute(
                "SELECT payload_json FROM market_regimes WHERE date <= ? ORDER BY date DESC LIMIT 1",
                (as_of_date,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT payload_json FROM market_regimes ORDER BY date DESC LIMIT 1"
            ).fetchone()
    if not row:
        return None
    return json.loads(row["payload_json"])


# ---------------------------------------------------------------------------
# 2. candidates
# ---------------------------------------------------------------------------
def save_candidates(
    candidates: list[dict[str, Any]],
    run_date: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    init_db(db_path)
    rdate = run_date or today_warsaw_str()
    ts = now_utc_iso()
    with connect(db_path) as conn:
        conn.execute("DELETE FROM candidates WHERE run_date = ?", (rdate,))
        for c in candidates:
            ticker = str(c["ticker"]).strip().upper()
            market = str(c.get("market") or ("GPW" if ticker.endswith(".WA") else "NYSE")).upper()
            currency = str(c.get("currency") or ("PLN" if market == "GPW" or ticker.endswith(".WA") else "USD")).upper()
            eg_trig = 1 if (c.get("earnings_guard") or {}).get("guard_triggered") else 0
            from_q = 1 if c.get("from_post_earnings_queue") else 0
            conn.execute(
                """
                INSERT INTO candidates (
                    run_date, ticker, name, market, path, currency, price,
                    change_30d_pct, pe_trailing, dividend_yield_pct, score,
                    earnings_guard_triggered, from_post_earnings_queue,
                    payload_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rdate,
                    ticker,
                    c.get("name"),
                    market,
                    str(c.get("path") or "Value"),
                    currency,
                    float(c.get("price") or 0.0),
                    c.get("change_30d_pct"),
                    c.get("pe_trailing"),
                    c.get("dividend_yield_pct"),
                    c.get("score"),
                    eg_trig,
                    from_q,
                    json.dumps(c, ensure_ascii=False),
                    ts,
                ),
            )
    return len(candidates)


def get_candidates(
    run_date: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        target_date = run_date
        if not target_date:
            row = conn.execute("SELECT MAX(run_date) AS d FROM candidates").fetchone()
            target_date = row["d"] if row else None
        if not target_date:
            return []
        rows = conn.execute(
            "SELECT payload_json FROM candidates WHERE run_date = ? ORDER BY score DESC, id ASC",
            (target_date,),
        ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def get_candidate_by_ticker(
    ticker: str,
    run_date: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    init_db(db_path)
    t_up = ticker.strip().upper()
    with connect(db_path) as conn:
        if run_date:
            row = conn.execute(
                "SELECT payload_json, run_date FROM candidates WHERE ticker = ? AND run_date = ? LIMIT 1",
                (t_up, run_date),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT payload_json, run_date FROM candidates WHERE ticker = ? ORDER BY run_date DESC LIMIT 1",
                (t_up,),
            ).fetchone()
    if not row:
        return None
    data = json.loads(row["payload_json"])
    data.setdefault("_run_date", row["run_date"])
    return data


# ---------------------------------------------------------------------------
# 3. post_earnings_queue
# ---------------------------------------------------------------------------
def upsert_post_earnings_queue(item: dict[str, Any], db_path: Path | str | None = None) -> None:
    init_db(db_path)
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO post_earnings_queue (
                ticker, market, path, earnings_date, recheck_after_date,
                deferred_at, reason, status, resolved_at, post_earnings_verdict
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker, earnings_date) DO UPDATE SET
                market = excluded.market,
                path = excluded.path,
                recheck_after_date = excluded.recheck_after_date,
                deferred_at = excluded.deferred_at,
                reason = excluded.reason,
                status = excluded.status,
                resolved_at = excluded.resolved_at,
                post_earnings_verdict = excluded.post_earnings_verdict
            """,
            (
                str(item["ticker"]).strip().upper(),
                str(item.get("market") or "").upper(),
                str(item.get("path") or "Value"),
                str(item["earnings_date"]),
                str(item["recheck_after_date"]),
                str(item.get("deferred_at") or today_warsaw_str()),
                item.get("reason") or "",
                str(item.get("status") or "deferred_before_earnings"),
                item.get("resolved_at"),
                item.get("post_earnings_verdict"),
            ),
        )


def list_post_earnings_queue(
    status: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM post_earnings_queue WHERE status = ? ORDER BY recheck_after_date ASC, id ASC",
                (status,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM post_earnings_queue ORDER BY recheck_after_date ASC, id ASC"
            ).fetchall()
    return [dict(r) for r in rows]


def get_due_post_earnings(
    as_of_date: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    ref = as_of_date or today_warsaw_str()
    with connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT * FROM post_earnings_queue
            WHERE status = 'deferred_before_earnings' AND recheck_after_date <= ?
            ORDER BY recheck_after_date ASC, id ASC
            """,
            (ref,),
        ).fetchall()
    return [dict(r) for r in rows]


def resolve_post_earnings_ticker(
    ticker: str,
    verdict: str = "Evaluated after earnings",
    resolved_date: str | None = None,
    db_path: Path | str | None = None,
) -> bool:
    init_db(db_path)
    t_up = ticker.strip().upper()
    res_d = resolved_date or today_warsaw_str()
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE post_earnings_queue
            SET status = 'rechecked', resolved_at = ?, post_earnings_verdict = ?
            WHERE ticker = ? AND status = 'deferred_before_earnings'
            """,
            (res_d, verdict, t_up),
        )
        return cur.rowcount > 0


# ---------------------------------------------------------------------------
# 4. decisions_history
# ---------------------------------------------------------------------------
def upsert_decision(record: dict[str, Any], db_path: Path | str | None = None) -> None:
    init_db(db_path)
    d_str = str(record.get("date") or today_warsaw_str())
    ticker = str(record["ticker"]).strip().upper()
    veto_flags = record.get("veto_flags")
    if isinstance(veto_flags, str):
        veto_flags_json = veto_flags
    else:
        veto_flags_json = json.dumps(veto_flags or [], ensure_ascii=False)

    payload_obj = record.get("payload")
    payload_json = (
        payload_obj
        if isinstance(payload_obj, str)
        else (json.dumps(payload_obj, ensure_ascii=False) if payload_obj is not None else None)
    )
    veto_passed_raw = record.get("veto_passed")
    veto_passed = None if veto_passed_raw is None else (1 if veto_passed_raw else 0)

    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO decisions_history (
                date, ticker, name, market, path, currency, price,
                committee_score, active_regime, ev_pct, asymmetry,
                full_kelly_pct, recommended_position_pct, veto_passed,
                veto_flags_json, verdict, reason, payload_json, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date, ticker) DO UPDATE SET
                name = COALESCE(excluded.name, decisions_history.name),
                market = COALESCE(excluded.market, decisions_history.market),
                path = COALESCE(excluded.path, decisions_history.path),
                currency = COALESCE(excluded.currency, decisions_history.currency),
                price = COALESCE(excluded.price, decisions_history.price),
                committee_score = COALESCE(excluded.committee_score, decisions_history.committee_score),
                active_regime = COALESCE(excluded.active_regime, decisions_history.active_regime),
                ev_pct = COALESCE(excluded.ev_pct, decisions_history.ev_pct),
                asymmetry = COALESCE(excluded.asymmetry, decisions_history.asymmetry),
                full_kelly_pct = COALESCE(excluded.full_kelly_pct, decisions_history.full_kelly_pct),
                recommended_position_pct = COALESCE(excluded.recommended_position_pct, decisions_history.recommended_position_pct),
                veto_passed = COALESCE(excluded.veto_passed, decisions_history.veto_passed),
                veto_flags_json = COALESCE(excluded.veto_flags_json, decisions_history.veto_flags_json),
                verdict = excluded.verdict,
                reason = COALESCE(excluded.reason, decisions_history.reason),
                payload_json = COALESCE(excluded.payload_json, decisions_history.payload_json),
                created_at_utc = excluded.created_at_utc
            """,
            (
                d_str,
                ticker,
                record.get("name"),
                str(record.get("market") or ("GPW" if ticker.endswith(".WA") else "NYSE")).upper(),
                str(record.get("path") or record.get("stock_type") or "Value"),
                record.get("currency"),
                record.get("price"),
                record.get("committee_score") if record.get("committee_score") is not None else record.get("score"),
                record.get("active_regime"),
                record.get("ev_pct"),
                record.get("asymmetry"),
                record.get("full_kelly_pct"),
                record.get("recommended_position_pct"),
                veto_passed,
                veto_flags_json,
                str(record.get("verdict") or record.get("status") or "Odrzucono"),
                record.get("reason") or "",
                payload_json,
                record.get("created_at_utc") or now_utc_iso(),
            ),
        )


def get_decisions_for_ticker(
    ticker: str,
    limit: int = 5,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    t_up = ticker.strip().upper()
    with connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM decisions_history WHERE ticker = ? ORDER BY date DESC, id DESC LIMIT ?",
            (t_up, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def get_decisions(
    run_date: str | None = None,
    limit: int = 50,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        if run_date:
            rows = conn.execute(
                "SELECT * FROM decisions_history WHERE date = ? ORDER BY id ASC",
                (run_date,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM decisions_history ORDER BY date DESC, ticker ASC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 5. paper_portfolio
# ---------------------------------------------------------------------------
def _row_to_portfolio_dict(row: sqlite3.Row) -> dict[str, Any]:
    """Return dual-compatible dict (Polish keys used across paper_portfolio + standard fields)."""
    d = dict(row)
    milestones = json.loads(d.get("milestones_json") or "{}")
    return {
        "id": d["id"],
        "ticker": d["ticker"],
        "rynek": d["market"],
        "typ": d["stock_type"],
        "waluta": d["currency"],
        "data_wejscia": d["entry_date"],
        "cena_wejscia": d["entry_price"],
        "ocena_komitetu": d["committee_score"],
        "teza_skrot": d["thesis_summary"],
        "glowne_ryzyko": d["main_risk"],
        "benchmark_ticker": d["benchmark_ticker"],
        "benchmark_cena_wejscia": d["benchmark_entry_price"],
        "return_30d": d["return_30d"],
        "return_90d": d["return_90d"],
        "return_180d": d["return_180d"],
        "alpha_vs_benchmark": d["alpha_vs_benchmark"],
        "milestones": milestones,
        "status": d["status"],
        "updated_at_utc": d["updated_at_utc"],
    }


def upsert_portfolio_position(pos: dict[str, Any], db_path: Path | str | None = None) -> None:
    init_db(db_path)
    milestones = pos.get("milestones")
    milestones_json = (
        milestones if isinstance(milestones, str) else json.dumps(milestones or {}, ensure_ascii=False)
    )
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO paper_portfolio (
                id, ticker, market, stock_type, currency, entry_date, entry_price,
                committee_score, thesis_summary, main_risk, benchmark_ticker,
                benchmark_entry_price, return_30d, return_90d, return_180d,
                alpha_vs_benchmark, milestones_json, status, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                ticker = excluded.ticker,
                market = excluded.market,
                stock_type = excluded.stock_type,
                currency = excluded.currency,
                entry_date = excluded.entry_date,
                entry_price = excluded.entry_price,
                committee_score = excluded.committee_score,
                thesis_summary = excluded.thesis_summary,
                main_risk = excluded.main_risk,
                benchmark_ticker = excluded.benchmark_ticker,
                benchmark_entry_price = excluded.benchmark_entry_price,
                return_30d = excluded.return_30d,
                return_90d = excluded.return_90d,
                return_180d = excluded.return_180d,
                alpha_vs_benchmark = excluded.alpha_vs_benchmark,
                milestones_json = excluded.milestones_json,
                status = excluded.status,
                updated_at_utc = excluded.updated_at_utc
            """,
            (
                str(pos["id"]),
                str(pos["ticker"]).strip().upper(),
                str(pos.get("rynek") or pos.get("market") or "").upper(),
                str(pos.get("typ") or pos.get("stock_type") or "Value"),
                str(pos.get("waluta") or pos.get("currency") or "USD").upper(),
                str(pos.get("data_wejscia") or pos.get("entry_date")),
                float(pos.get("cena_wejscia") if pos.get("cena_wejscia") is not None else pos["entry_price"]),
                pos.get("ocena_komitetu") if pos.get("ocena_komitetu") is not None else pos.get("committee_score"),
                pos.get("teza_skrot") if pos.get("teza_skrot") is not None else pos.get("thesis_summary"),
                pos.get("glowne_ryzyko") if pos.get("glowne_ryzyko") is not None else pos.get("main_risk"),
                str(pos["benchmark_ticker"]),
                float(
                    pos.get("benchmark_cena_wejscia")
                    if pos.get("benchmark_cena_wejscia") is not None
                    else pos["benchmark_entry_price"]
                ),
                pos.get("return_30d"),
                pos.get("return_90d"),
                pos.get("return_180d"),
                pos.get("alpha_vs_benchmark"),
                milestones_json,
                str(pos.get("status") or "active"),
                now_utc_iso(),
            ),
        )


def list_portfolio_positions(
    include_closed: bool = True,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        if include_closed:
            rows = conn.execute(
                "SELECT * FROM paper_portfolio ORDER BY entry_date DESC, id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM paper_portfolio WHERE status != 'closed' ORDER BY entry_date DESC, id ASC"
            ).fetchall()
    return [_row_to_portfolio_dict(r) for r in rows]


def get_portfolio_position(pos_id: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    init_db(db_path)
    with connect(db_path) as conn:
        row = conn.execute("SELECT * FROM paper_portfolio WHERE id = ?", (pos_id,)).fetchone()
    return _row_to_portfolio_dict(row) if row else None


def has_recent_portfolio_entry(
    ticker: str,
    ref_date_str: str,
    window_days: int = 14,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    init_db(db_path)
    t_up = ticker.strip().upper()
    ref_d = datetime.strptime(ref_date_str, "%Y-%m-%d").date()
    min_d = (ref_d - timedelta(days=window_days)).strftime("%Y-%m-%d")
    max_d = (ref_d + timedelta(days=window_days)).strftime("%Y-%m-%d")
    with connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT * FROM paper_portfolio
            WHERE ticker = ? AND entry_date >= ? AND entry_date <= ?
            ORDER BY entry_date DESC LIMIT 1
            """,
            (t_up, min_d, max_d),
        ).fetchone()
    return _row_to_portfolio_dict(row) if row else None


# ---------------------------------------------------------------------------
# 6. thesis_reviews
# ---------------------------------------------------------------------------
def save_thesis_reviews(
    positions: list[dict[str, Any]],
    review_date: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    init_db(db_path)
    rdate = review_date or today_warsaw_str()
    ts = now_utc_iso()
    with connect(db_path) as conn:
        for p in positions:
            conn.execute(
                """
                INSERT INTO thesis_reviews (
                    review_date, ticker, name, market, source, thesis,
                    current_price, pnl_since_entry_pct, status,
                    fresh_earnings_14d, red_flags_json, payload_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(review_date, ticker) DO UPDATE SET
                    name = excluded.name,
                    market = excluded.market,
                    source = excluded.source,
                    thesis = excluded.thesis,
                    current_price = excluded.current_price,
                    pnl_since_entry_pct = excluded.pnl_since_entry_pct,
                    status = excluded.status,
                    fresh_earnings_14d = excluded.fresh_earnings_14d,
                    red_flags_json = excluded.red_flags_json,
                    payload_json = excluded.payload_json,
                    created_at_utc = excluded.created_at_utc
                """,
                (
                    rdate,
                    str(p["ticker"]).strip().upper(),
                    p.get("name"),
                    str(p.get("market") or "").upper(),
                    str(p.get("source") or "watchlist"),
                    p.get("thesis") or "",
                    p.get("current_price"),
                    p.get("pnl_since_entry_pct"),
                    str(p.get("status") or "INTACT"),
                    1 if p.get("fresh_earnings_within_14d") else 0,
                    json.dumps(p.get("red_flags") or [], ensure_ascii=False),
                    json.dumps(p, ensure_ascii=False),
                    ts,
                ),
            )
    return len(positions)


def get_thesis_reviews(
    review_date: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        target_date = review_date
        if not target_date:
            row = conn.execute("SELECT MAX(review_date) AS d FROM thesis_reviews").fetchone()
            target_date = row["d"] if row else None
        if not target_date:
            return []
        rows = conn.execute(
            "SELECT payload_json FROM thesis_reviews WHERE review_date = ? ORDER BY ticker ASC",
            (target_date,),
        ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


# ---------------------------------------------------------------------------
# 7. price_cache
# ---------------------------------------------------------------------------
def get_cache(
    ticker: str,
    cache_type: str,
    date_str: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    init_db(db_path)
    d = date_str or today_warsaw_str()
    t = ticker.strip().upper()
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT source, date, payload_json, fetched_at_utc FROM price_cache WHERE ticker = ? AND cache_type = ? AND date = ?",
            (t, cache_type, d),
        ).fetchone()
    if not row:
        return None
    return {
        "ticker": t,
        "cache_type": cache_type,
        "source": row["source"],
        "date": row["date"],
        "fetched_at_utc": row["fetched_at_utc"],
        "payload": json.loads(row["payload_json"]),
    }


def set_cache(
    ticker: str,
    cache_type: str,
    source: str,
    payload: Any,
    date_str: str | None = None,
    db_path: Path | str | None = None,
) -> None:
    init_db(db_path)
    d = date_str or today_warsaw_str()
    t = ticker.strip().upper()
    with connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO price_cache (ticker, cache_type, source, date, payload_json, fetched_at_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker, cache_type, date) DO UPDATE SET
                source = excluded.source,
                payload_json = excluded.payload_json,
                fetched_at_utc = excluded.fetched_at_utc
            """,
            (t, cache_type, source, d, json.dumps(payload, ensure_ascii=False), now_utc_iso()),
        )


def get_latest_cached_macro(db_path: Path | str | None = None) -> dict[str, Any] | None:
    init_db(db_path)
    with connect(db_path) as conn:
        row = conn.execute(
            "SELECT payload_json FROM price_cache WHERE ticker = '__MACRO__' AND cache_type = 'macro_snapshot' ORDER BY date DESC LIMIT 1"
        ).fetchone()
    return json.loads(row["payload_json"]) if row else None


# ---------------------------------------------------------------------------
# 8. system_runs
# ---------------------------------------------------------------------------
def log_system_run(
    script_name: str,
    started_at_utc: str,
    finished_at_utc: str,
    duration_sec: float,
    status: str,
    exit_code: int = 0,
    processed_count: int = 0,
    error_type: str | None = None,
    error_message: str | None = None,
    traceback_tail: str | None = None,
    run_date: str | None = None,
    db_path: Path | str | None = None,
) -> int:
    init_db(db_path)
    rdate = run_date or today_warsaw_str()
    with connect(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO system_runs (
                script_name, started_at_utc, finished_at_utc, run_date,
                duration_sec, status, exit_code, processed_count,
                error_type, error_message, traceback_tail
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                script_name,
                started_at_utc,
                finished_at_utc,
                rdate,
                round(float(duration_sec), 3),
                status.upper(),
                int(exit_code),
                int(processed_count),
                error_type,
                error_message,
                traceback_tail,
            ),
        )
        return int(cur.lastrowid)


def get_system_runs(
    since_date: str | None = None,
    limit: int = 100,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    init_db(db_path)
    with connect(db_path) as conn:
        if since_date:
            rows = conn.execute(
                "SELECT * FROM system_runs WHERE run_date >= ? ORDER BY id DESC LIMIT ?",
                (since_date, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM system_runs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Agent-friendly CLI state dumper
# ---------------------------------------------------------------------------
def dump_today_data(
    section: str = "all",
    as_of_date: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Assemble today's (or latest available) structured state from SQLite for agents."""
    ref = as_of_date or today_warsaw_str()
    out: dict[str, Any] = {"date": ref, "db_path": str(resolve_db_path(db_path))}

    if section in ("all", "regime"):
        out["market_regime"] = get_latest_market_regime(as_of_date=ref, db_path=db_path)
    if section in ("all", "macro"):
        out["macro_context"] = get_latest_cached_macro(db_path=db_path)
    if section in ("all", "thesis"):
        out["thesis_reviews"] = get_thesis_reviews(review_date=None, db_path=db_path)
    if section in ("all", "candidates"):
        out["candidates"] = get_candidates(run_date=None, db_path=db_path)
    if section in ("all", "queue"):
        out["post_earnings_queue"] = list_post_earnings_queue(status="deferred_before_earnings", db_path=db_path)
    if section in ("all", "decisions"):
        out["decisions_history"] = get_decisions(run_date=None, limit=25, db_path=db_path)
    if section in ("all", "portfolio"):
        out["paper_portfolio"] = list_portfolio_positions(include_closed=False, db_path=db_path)
    if section in ("all", "runs"):
        out["system_runs"] = get_system_runs(since_date=ref, limit=20, db_path=db_path)

    return out


def format_dump_markdown(data: dict[str, Any]) -> str:
    """Format SQLite snapshot into concise Markdown for LLM agents."""
    lines: list[str] = [f"# Stan Komitetu SQLite ({data['date']})", ""]

    if "market_regime" in data:
        reg = data["market_regime"]
        lines.append("## Reżim Rynkowy (`market_regimes`)")
        if reg:
            lines.append(f"- **Nagłówek:** `{reg.get('report_header')}`")
            lines.append(f"- **USA:** `{reg.get('regime_us')}` | **GPW:** `{reg.get('regime_gpw')}` (data: {reg.get('date')})")
            dp = reg.get("decision_params") or {}
            for mkt in ("USA", "GPW"):
                if mkt in dp:
                    p = dp[mkt]
                    lines.append(
                        f"- **Progi {mkt}:** EV >= `{p['min_ev_pct']}%`, Asymetria >= `{p['min_asymmetry']}`, "
                        f"Kelly `{p['kelly_multiplier']}x` (cap `{p['max_position_pct']}%`), typy: `{', '.join(p['allowed_types'])}`"
                    )
        else:
            lines.append("- Brak danych reżimu — uruchom `regime_detector.py`.")
        lines.append("")

    if "macro_context" in data:
        mac = data["macro_context"]
        lines.append("## Kontekst Makro (`price_cache:macro_snapshot`)")
        if mac:
            inds = mac.get("indicators") or {}
            for k in ("us10y", "pl10y", "eurpln", "usdpln", "brent", "copper", "gold", "vix"):
                if k in inds:
                    v = inds[k]
                    chg = f"{v.get('change_30d_bps'):+.1f} pb/30d" if v.get("change_30d_bps") is not None else (
                        f"{v.get('change_30d_pct'):+.2f}%/30d" if v.get("change_30d_pct") is not None else "n/a"
                    )
                    lines.append(f"- **{v.get('label', k)}:** `{v.get('last')}` ({chg})")
        else:
            lines.append("- Brak snapshotu makro — uruchom `macro_context.py`.")
        lines.append("")

    if "thesis_reviews" in data:
        tr = data["thesis_reviews"] or []
        lines.append(f"## Strażnik Tezy (`thesis_reviews`: {len(tr)} pozycji)")
        if tr:
            lines.append("| Ticker | Rynek | Cena | PnL | Status | Red Flags |")
            lines.append("|---|---|---:|---:|---|---|")
            for p in tr:
                flags = "; ".join(p.get("red_flags") or []) or "brak"
                pnl = f"{p['pnl_since_entry_pct']:+.2f}%" if p.get("pnl_since_entry_pct") is not None else "n/a"
                lines.append(f"| {p['ticker']} | {p['market']} | {p.get('current_price')} | {pnl} | {p['status']} | {flags} |")
        else:
            lines.append("- Brak zapisanych przeglądów.")
        lines.append("")

    if "candidates" in data:
        cands = data["candidates"] or []
        lines.append(f"## Kandydaci (`candidates`: {len(cands)})")
        if cands:
            lines.append("| Ticker | Nazwa | Rynek | Typ | Waluta | Cena | 30d | P/E | Div% | Score | Earnings Guard |")
            lines.append("|---|---|---|---|---|---:|---:|---:|---:|---:|---|")
            for c in cands:
                eg = c.get("earnings_guard") or {}
                eg_str = f"HOLD ({eg.get('business_days_until_earnings')}d -> {eg.get('next_earnings_date')})" if eg.get("guard_triggered") else str(eg.get("status", "CLEAR"))
                lines.append(
                    f"| {c['ticker']} | {c.get('name', '')} | {c.get('market')} | {c.get('path')} | "
                    f"{c.get('currency')} | {c.get('price')} | {c.get('change_30d_pct')}% | "
                    f"{c.get('pe_trailing')} | {c.get('dividend_yield_pct')}% | {c.get('score')} | {eg_str} |"
                )
        else:
            lines.append("- Brak kandydatów.")
        lines.append("")

    if "post_earnings_queue" in data:
        q = data["post_earnings_queue"] or []
        lines.append(f"## Kolejka po wynikach (`post_earnings_queue`: {len(q)} aktywnych)")
        for item in q:
            lines.append(
                f"- `{item['ticker']}` ({item['market']}, {item['path']}): raport `{item['earnings_date']}`, "
                f"re-ewaluacja od `{item['recheck_after_date']}` — {item.get('reason', '')}"
            )
        if not q:
            lines.append("- Kolejka pusta.")
        lines.append("")

    if "paper_portfolio" in data:
        pf = data["paper_portfolio"] or []
        lines.append(f"## Aktywny Portfel Wirtualny (`paper_portfolio`: {len(pf)})")
        for p in pf:
            lines.append(
                f"- `{p['id']}` ({p['rynek']} | {p['typ']}): wejście `{p['cena_wejscia']} {p['waluta']}` "
                f"vs `{p['benchmark_ticker']}` `{p['benchmark_cena_wejscia']}` | status `{p['status']}`"
            )
        if not pf:
            lines.append("- Brak aktywnych pozycji.")
        lines.append("")

    if "decisions_history" in data:
        decs = data["decisions_history"] or []
        lines.append(f"## Ostatnie Decyzje (`decisions_history`: {len(decs)})")
        for d in decs[:10]:
            ev_s = f", EV={d['ev_pct']}%" if d.get("ev_pct") is not None else ""
            lines.append(
                f"- `{d['date']}` **{d['ticker']}** ({d['market']}, {d['path']}): `{d['verdict']}` "
                f"(cena={d.get('price')} {d.get('currency') or ''}, ocena={d.get('committee_score')}{ev_s})"
            )
        lines.append("")

    if "system_runs" in data:
        runs = data["system_runs"] or []
        lines.append(f"## Dzisiejsze Przebiegi (`system_runs`: {len(runs)})")
        for r in runs[:10]:
            lines.append(
                f"- `{r['script_name']}` | `{r['status']}` | {r.get('duration_sec')}s | przetworzono: {r.get('processed_count')}"
            )
        if not runs:
            lines.append("- Brak wpisów w system_runs na dzisiaj.")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="SQLite WAL database manager for gpw-nyse-komitet.")
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db")
    parser.add_argument("--init", action="store_true", help="Initialize database schema (WAL mode).")
    parser.add_argument("--dump-today", action="store_true", help="Dump today's / latest state for agents.")
    parser.add_argument(
        "--section",
        default="all",
        choices=["all", "regime", "macro", "thesis", "candidates", "queue", "decisions", "portfolio", "runs"],
        help="Section to include in --dump-today.",
    )
    parser.add_argument("--format", dest="fmt", default="md", choices=["md", "json"], help="Output format for --dump-today.")
    parser.add_argument("--dump-audit-due", action="store_true", help="Dump paper_portfolio entries due for 30/90/180d audit.")
    parser.add_argument("--stats", action="store_true", help="Print row counts for all tables.")
    parser.add_argument("--checkpoint", action="store_true", help="Run PRAGMA wal_checkpoint(TRUNCATE).")
    args = parser.parse_args()

    if args.init:
        p = init_db(args.db)
        print(f"[OK] Zainicjalizowano bazę SQLite (WAL): {p}")
    if args.checkpoint:
        checkpoint_wal(args.db)
        print("[OK] Wykonano WAL checkpoint (TRUNCATE).")
    if args.stats:
        print(json.dumps(get_table_stats(args.db), ensure_ascii=False, indent=2))
    if args.dump_today:
        data = dump_today_data(section=args.section, db_path=args.db)
        if args.fmt == "json":
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(format_dump_markdown(data))
    if args.dump_audit_due:
        import paper_portfolio
        due = paper_portfolio.evaluate_portfolio(db_path=resolve_db_path(args.db))
        print(json.dumps(due, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
