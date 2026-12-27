#!/usr/bin/env python3
"""Market Regime Detector (GPW + USA) using data_provider.py & SQLite (`market_regimes`).

Fetches 250+ trading days via `data_provider.get_ohlcv` (with daily `price_cache`):
- S&P 500 (`^GSPC`) -> close vs SMA200, drawdown from 52w high
- GPW (`WIG.WA` -> Stooq `wig` first, auto-fallback to `ETFBW20TR.WA`/`EPOL` on yfinance)
- VIX (`^VIX`) -> current volatility level
- US 10Y Treasury Yield (`^TNX`) -> current yield & 30-day change in basis points

Classifies USA and GPW independently (`RISK_ON` / `NEUTRAL` / `RISK_OFF`) and persists
the result into SQLite table `market_regimes` (`data/komitet.db`).

CLI usage:
    python regime_detector.py [--no-cache] [--db data/komitet.db] [--json]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

import data_provider
import db

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

GPW_INDEX_TICKER = "WIG.WA"

REGIME_PARAMS: dict[str, dict[str, Any]] = {
    "RISK_ON": {
        "label": "Hossa",
        "min_ev_pct": 12.0,
        "min_asymmetry": 1.8,
        "kelly_multiplier": 0.25,
        "max_position_pct": 5.0,
        "allowed_types": ["Value", "Growth"],
        "block_growth": False,
    },
    "NEUTRAL": {
        "label": "Rynek boczny / podwyższona ostrożność",
        "min_ev_pct": 15.0,
        "min_asymmetry": 2.0,
        "kelly_multiplier": 0.20,
        "max_position_pct": 3.5,
        "allowed_types": ["Value", "Growth"],
        "block_growth": False,
    },
    "RISK_OFF": {
        "label": "Bessa / Kryzys",
        "min_ev_pct": 20.0,
        "min_asymmetry": 2.5,
        "kelly_multiplier": 0.15,
        "max_position_pct": 2.5,
        "allowed_types": ["Value"],
        "block_growth": True,
    },
}

REGIME_SEVERITY = {"RISK_ON": 0, "NEUTRAL": 1, "RISK_OFF": 2}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("regime_detector")


def compute_index_metrics(closes: pd.Series, ticker: str, label: str, source: str = "yfinance") -> dict[str, Any]:
    """Compute SMA200, distance to SMA200, 52-week high drawdown, and 30d change from daily closes."""
    closes = closes.dropna()
    if len(closes) < 200:
        raise ValueError(f"Za mało danych dla {ticker}: {len(closes)} sesji (wymagane >= 200 dla SMA200).")

    last_val = float(closes.iloc[-1])
    last_ts = closes.index[-1]
    date_str = last_ts.strftime("%Y-%m-%d") if hasattr(last_ts, "strftime") else str(last_ts)[:10]

    sma200 = float(closes.tail(200).mean())
    vs_sma200_pct = ((last_val / sma200) - 1.0) * 100.0
    above_sma200 = last_val > sma200

    window_52w = closes.tail(252)
    high_52w = float(window_52w.max())
    drawdown_52w_pct = ((last_val / high_52w) - 1.0) * 100.0

    if isinstance(closes.index, pd.DatetimeIndex):
        target_30d = last_ts - pd.Timedelta(days=30)
        older = closes.loc[closes.index <= target_30d]
        val_30d = float(older.iloc[-1]) if not older.empty else float(closes.iloc[max(0, len(closes) - 22)])
    else:
        val_30d = float(closes.iloc[max(0, len(closes) - 22)])
    change_30d_pct = ((last_val / val_30d) - 1.0) * 100.0 if val_30d else 0.0

    return {
        "ticker": ticker,
        "label": label,
        "source": source,
        "date": date_str,
        "sessions_analyzed": int(len(closes)),
        "close": round(last_val, 2),
        "sma200": round(sma200, 2),
        "vs_sma200_pct": round(vs_sma200_pct, 2),
        "above_sma200": bool(above_sma200),
        "high_52w": round(high_52w, 2),
        "drawdown_52w_pct": round(drawdown_52w_pct, 2),
        "change_30d_pct": round(change_30d_pct, 2),
    }


def compute_us10y_metrics(closes: pd.Series, ticker: str = "^TNX") -> dict[str, Any]:
    """Compute US 10Y Treasury yield (%) and 30-day change in basis points."""
    closes = closes.dropna()
    if closes.empty:
        raise ValueError(f"Brak danych dla {ticker}.")

    last_val = float(closes.iloc[-1])
    last_ts = closes.index[-1]
    date_str = last_ts.strftime("%Y-%m-%d") if hasattr(last_ts, "strftime") else str(last_ts)[:10]

    if isinstance(closes.index, pd.DatetimeIndex):
        target_30d = last_ts - pd.Timedelta(days=30)
        older = closes.loc[closes.index <= target_30d]
        val_30d = float(older.iloc[-1]) if not older.empty else float(closes.iloc[max(0, len(closes) - 22)])
    else:
        val_30d = float(closes.iloc[max(0, len(closes) - 22)])

    change_30d_bps = (last_val - val_30d) * 100.0
    return {
        "ticker": ticker,
        "date": date_str,
        "yield_pct": round(last_val, 3),
        "yield_30d_ago_pct": round(val_30d, 3),
        "change_30d_bps": round(change_30d_bps, 1),
    }


def compute_vix_metrics(closes: pd.Series, ticker: str = "^VIX") -> dict[str, Any]:
    """Compute current VIX level and 20-session average."""
    closes = closes.dropna()
    if closes.empty:
        raise ValueError(f"Brak danych dla {ticker}.")
    last_val = float(closes.iloc[-1])
    last_ts = closes.index[-1]
    date_str = last_ts.strftime("%Y-%m-%d") if hasattr(last_ts, "strftime") else str(last_ts)[:10]
    sma20 = float(closes.tail(20).mean())
    return {
        "ticker": ticker,
        "date": date_str,
        "current": round(last_val, 2),
        "sma20": round(sma20, 2),
    }


def classify_market_regime(
    index_metrics: dict[str, Any],
    vix_current: float,
    us10y_change_30d_bps: float,
) -> dict[str, Any]:
    """Classify a market into RISK_ON, NEUTRAL, or RISK_OFF with transparent 0-100 scoring."""
    above_sma200 = bool(index_metrics["above_sma200"])
    vs_sma200_pct = float(index_metrics["vs_sma200_pct"])
    dd_52w = float(index_metrics["drawdown_52w_pct"])

    pts_trend = 40 if above_sma200 else (20 if vs_sma200_pct >= -3.0 else 0)
    pts_drawdown = 20 if dd_52w > -5.0 else (10 if dd_52w > -10.0 else 0)
    pts_vix = 25 if vix_current < 18.0 else (12 if vix_current <= 25.0 else 0)
    pts_rates = 15 if us10y_change_30d_bps < 40.0 else (5 if us10y_change_30d_bps < 60.0 else 0)
    score = pts_trend + pts_drawdown + pts_vix + pts_rates

    reasons: list[str] = []
    reasons.append(f"Indeks {'nad' if above_sma200 else 'poniżej'} SMA200 ({vs_sma200_pct:+.2f}%)")
    if dd_52w <= -10.0:
        reasons.append(f"Korekta >10% od 52wH ({dd_52w:.2f}%)")
    else:
        reasons.append(f"Dystans od 52wH: {dd_52w:.2f}%")

    if vix_current < 18.0:
        reasons.append(f"Niska zmienność VIX ({vix_current:.2f} < 18)")
    elif vix_current <= 25.0:
        reasons.append(f"Podwyższony VIX ({vix_current:.2f} w strefie 18–25)")
    else:
        reasons.append(f"Wysoki VIX ({vix_current:.2f} > 25 — stres rynkowy)")

    if us10y_change_30d_bps >= 40.0:
        reasons.append(f"Gwałtowny skok US10Y ({us10y_change_30d_bps:+.1f} pb / 30d >= +40 pb)")
    else:
        reasons.append(f"Stabilny US10Y ({us10y_change_30d_bps:+.1f} pb / 30d < +40 pb)")

    if (not above_sma200) and (vix_current > 25.0 or dd_52w <= -10.0):
        regime = "RISK_OFF"
    elif above_sma200 and vix_current < 18.0 and us10y_change_30d_bps < 40.0:
        regime = "RISK_ON"
    else:
        regime = "NEUTRAL"

    return {
        "regime": regime,
        "label": REGIME_PARAMS[regime]["label"],
        "score": score,
        "score_breakdown": {
            "trend_sma200": pts_trend,
            "drawdown_52w": pts_drawdown,
            "vix": pts_vix,
            "us10y_shock": pts_rates,
        },
        "reasons": reasons,
    }


def get_decision_params(regime: str) -> dict[str, Any]:
    key = regime.strip().upper()
    if key not in REGIME_PARAMS:
        raise ValueError(f"Nieznany reżim rynkowy: {regime!r}. Dozwolone: {list(REGIME_PARAMS)}")
    return dict(REGIME_PARAMS[key])


def build_report_header(
    regime_gpw: str,
    regime_us: str,
    vix_current: float,
    us10y_yield_pct: float,
    us10y_change_30d_bps: float,
) -> str:
    return (
        f"Reżim GPW: {regime_gpw} | Reżim USA: {regime_us} | "
        f"VIX: {vix_current:.2f} | US10Y: {us10y_yield_pct:.2f}% ({us10y_change_30d_bps:+.1f} pb/30d)"
    )


def detect_market_regime(
    db_path: Path | str | None = None,
    use_cache: bool = True,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch 250+ session data via data_provider, classify USA & GPW regimes, and store in SQLite."""
    now_utc = datetime.now(timezone.utc)
    now_pl = now_utc.astimezone(WARSAW_TZ)
    today_str = now_pl.strftime("%Y-%m-%d")

    logger.info("Pobieram dane reżimowe (^GSPC, %s/Stooq->proxy, ^VIX, ^TNX | cache=%s)...", GPW_INDEX_TICKER, use_cache)
    sp500_o = data_provider.get_ohlcv("^GSPC", period_days=260, use_cache=use_cache, db_path=db_path, min_rows=200)
    gpw_o = data_provider.get_ohlcv(GPW_INDEX_TICKER, period_days=260, use_cache=use_cache, db_path=db_path, min_rows=200)
    vix_o = data_provider.get_ohlcv("^VIX", period_days=260, use_cache=use_cache, db_path=db_path, min_rows=20)
    tnx_o = data_provider.get_ohlcv("^TNX", period_days=260, use_cache=use_cache, db_path=db_path, min_rows=20)

    if not sp500_o or not gpw_o or not vix_o or not tnx_o:
        raise RuntimeError("Nie udało się pobrać wymaganych serii z data_provider (^GSPC, GPW, ^VIX, ^TNX).")

    sp500_m = compute_index_metrics(data_provider.to_close_series(sp500_o), "^GSPC", "S&P 500", source=sp500_o["source"])
    gpw_used_ticker = gpw_o.get("proxy_ticker") or gpw_o["ticker"]
    gpw_label = (
        "WIG (Stooq GPW)"
        if gpw_o["source"] == "stooq"
        else f"Proxy GPW ({gpw_used_ticker}, fallback yfinance)"
    )
    gpw_m = compute_index_metrics(data_provider.to_close_series(gpw_o), gpw_used_ticker, gpw_label, source=gpw_o["source"])
    vix_m = compute_vix_metrics(data_provider.to_close_series(vix_o), "^VIX")
    tnx_m = compute_us10y_metrics(data_provider.to_close_series(tnx_o), "^TNX")

    wig_spot = None
    if gpw_used_ticker != "WIG.WA":
        spot_p = data_provider.get_latest_price("WIG.WA", use_cache=use_cache, db_path=db_path)
        if spot_p:
            wig_spot = {
                "ticker": "WIG.WA",
                "close": round(float(spot_p["price"]), 2),
                "source": spot_p.get("source"),
            }

    us_cls = classify_market_regime(sp500_m, vix_m["current"], tnx_m["change_30d_bps"])
    gpw_cls = classify_market_regime(gpw_m, vix_m["current"], tnx_m["change_30d_bps"])

    regime_us = us_cls["regime"]
    regime_gpw = gpw_cls["regime"]
    global_regime = regime_us if REGIME_SEVERITY[regime_us] >= REGIME_SEVERITY[regime_gpw] else regime_gpw

    header = build_report_header(
        regime_gpw=regime_gpw,
        regime_us=regime_us,
        vix_current=vix_m["current"],
        us10y_yield_pct=tnx_m["yield_pct"],
        us10y_change_30d_bps=tnx_m["change_30d_bps"],
    )

    payload: dict[str, Any] = {
        "date": today_str,
        "generated_at_utc": now_utc.isoformat(),
        "generated_at_warsaw": now_pl.strftime("%Y-%m-%d %H:%M %Z"),
        "regime_us": regime_us,
        "regime_gpw": regime_gpw,
        "global_regime": global_regime,
        "report_header": header,
        "classification": {"USA": us_cls, "GPW": gpw_cls},
        "metrics": {
            "sp500": sp500_m,
            "gpw": gpw_m,
            "wig_spot": wig_spot,
            "vix": vix_m,
            "us10y": tnx_m,
        },
        "decision_params": {
            "USA": get_decision_params(regime_us),
            "GPW": get_decision_params(regime_gpw),
        },
    }

    db.save_market_regime(payload, db_path=db_path)
    logger.info("[OK] Zapisano reżim rynkowy do SQLite (`market_regimes`) | PROCESSED_COUNT=2")

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Market Regime Detector (GPW + USA -> SQLite).")
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db.")
    parser.add_argument("--no-cache", action="store_true", help="Wymuś odświeżenie notowań z pominięciem price_cache.")
    parser.add_argument("--output", type=Path, default=None, help="Opcjonalny eksport JSON.")
    parser.add_argument("--json", action="store_true", help="Wypisz pełny JSON na stdout.")
    args = parser.parse_args()

    try:
        payload = detect_market_regime(db_path=args.db, use_cache=not args.no_cache, output_path=args.output)
    except Exception as exc:
        logger.error("Błąd detekcji reżimu: %s", exc)
        sys.exit(1)

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    print(f"=== MARKET REGIME DETECTOR ({payload['date']}) ===")
    print(payload["report_header"])
    print(
        f"  USA ({payload['regime_us']}, {payload['classification']['USA']['score']}/100): "
        f"S&P 500={payload['metrics']['sp500']['close']} vs SMA200={payload['metrics']['sp500']['sma200']} "
        f"({payload['metrics']['sp500']['vs_sma200_pct']:+.2f}%), 52wDD={payload['metrics']['sp500']['drawdown_52w_pct']:.2f}%"
    )
    print(
        f"  GPW ({payload['regime_gpw']}, {payload['classification']['GPW']['score']}/100, src={payload['metrics']['gpw']['source']}): "
        f"{payload['metrics']['gpw']['ticker']}={payload['metrics']['gpw']['close']} vs SMA200={payload['metrics']['gpw']['sma200']} "
        f"({payload['metrics']['gpw']['vs_sma200_pct']:+.2f}%), 52wDD={payload['metrics']['gpw']['drawdown_52w_pct']:.2f}%"
    )
    for mkt in ("USA", "GPW"):
        p = payload["decision_params"][mkt]
        print(
            f"  Progi {mkt}: EV>={p['min_ev_pct']}% | Asymetria>={p['min_asymmetry']} | "
            f"Kelly={p['kelly_multiplier']}x (cap {p['max_position_pct']}%) | Typy={','.join(p['allowed_types'])}"
        )


if __name__ == "__main__":
    main()
