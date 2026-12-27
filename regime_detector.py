#!/usr/bin/env python3
"""Market Regime Detector (GPW + USA) using yfinance 250+ session history.

Fetches last ~400 calendar/trading days for:
- S&P 500 (`^GSPC`) -> close vs SMA200, drawdown from 52w high
- GPW proxy (`ETFBW20TR.WA` in PLN, fallback `EPOL`; plus optional spot `WIG.WA`) -> close vs SMA200, drawdown from 52w high
- VIX (`^VIX`) -> current volatility level
- US 10Y Treasury Yield (`^TNX`) -> current yield & 30-day change in basis points

Classifies each market independently into `RISK_ON`, `NEUTRAL`, or `RISK_OFF`
and writes `data/market_regime.json` with exact decision thresholds for `decision_engine.py`.

CLI usage:
    python regime_detector.py
    python regime_detector.py --output data/market_regime.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_OUTPUT_PATH = ROOT_DIR / "data" / "market_regime.json"

GPW_PRIMARY_TICKER = "ETFBW20TR.WA"
GPW_FALLBACK_TICKER = "EPOL"
GPW_SPOT_TICKER = "WIG.WA"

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


def fetch_close_series(ticker: str, period: str = "400d", retries: int = 3) -> pd.Series | None:
    """Fetch daily closing prices from yfinance with retry on transient DNS/network errors."""
    for attempt in range(retries):
        try:
            hist = yf.Ticker(ticker).history(period=period, auto_adjust=True)
            if hist is not None and not hist.empty and "Close" in hist.columns:
                closes = hist["Close"].dropna()
                if not closes.empty:
                    return closes
        except Exception as exc:
            logger.warning("Błąd pobierania historii %s (próba %d/%d): %s", ticker, attempt + 1, retries, exc)
        if attempt < retries - 1:
            time.sleep(1.5)
    return None


def fetch_spot_snapshot(ticker: str) -> dict[str, Any] | None:
    """Fetch optional spot reference (e.g. WIG.WA where Yahoo returns 1-row spot + 52w high)."""
    for attempt in range(2):
        try:
            tk = yf.Ticker(ticker)
            info = tk.info or {}
            price = info.get("regularMarketPrice") or info.get("previousClose")
            high_52w = info.get("fiftyTwoWeekHigh")
            if price is not None:
                p = float(price)
                dd = round(((p / float(high_52w)) - 1.0) * 100.0, 2) if high_52w else None
                return {
                    "ticker": ticker,
                    "close": round(p, 2),
                    "high_52w": round(float(high_52w), 2) if high_52w else None,
                    "drawdown_52w_pct": dd,
                    "note": "Odczyt punktowy (Yahoo zwraca 1 sesję dla WIG.WA; SMA200 liczone z ETFBW20TR.WA).",
                }
        except Exception as exc:
            logger.debug("Spot fetch %s failed (attempt %d): %s", ticker, attempt + 1, exc)
            time.sleep(1.0)
    return None


def compute_index_metrics(closes: pd.Series, ticker: str, label: str) -> dict[str, Any]:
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

    # 30-calendar-day change (fallback to ~21 trading days if non-DatetimeIndex)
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
    """Classify a market into RISK_ON, NEUTRAL, or RISK_OFF with transparent 0-100 scoring.

    Rules:
    - RISK_OFF: index below SMA200 AND (VIX > 25 OR drawdown from 52w high <= -10.0%).
    - RISK_ON:  index above SMA200 AND VIX < 18 AND US10Y 30d change < +40 bps.
    - NEUTRAL:  mixed signals in all other cases.
    """
    above_sma200 = bool(index_metrics["above_sma200"])
    vs_sma200_pct = float(index_metrics["vs_sma200_pct"])
    dd_52w = float(index_metrics["drawdown_52w_pct"])

    # Transparent 0-100 scoring breakdown
    pts_trend = 40 if above_sma200 else (20 if vs_sma200_pct >= -3.0 else 0)
    pts_drawdown = 20 if dd_52w > -5.0 else (10 if dd_52w > -10.0 else 0)
    pts_vix = 25 if vix_current < 18.0 else (12 if vix_current <= 25.0 else 0)
    pts_rates = 15 if us10y_change_30d_bps < 40.0 else (5 if us10y_change_30d_bps < 60.0 else 0)
    score = pts_trend + pts_drawdown + pts_vix + pts_rates

    reasons: list[str] = []
    if above_sma200:
        reasons.append(f"Indeks nad SMA200 ({vs_sma200_pct:+.2f}%)")
    else:
        reasons.append(f"Indeks poniżej SMA200 ({vs_sma200_pct:+.2f}%)")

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
    """Return a fresh copy of decision parameters for a given regime name."""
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
    """Format the standard one-line regime header for daily reports and Gmail alerts."""
    return (
        f"Reżim GPW: {regime_gpw} | Reżim USA: {regime_us} | "
        f"VIX: {vix_current:.2f} | US10Y: {us10y_yield_pct:.2f}% ({us10y_change_30d_bps:+.1f} pb/30d)"
    )


def detect_market_regime(output_path: Path | None = DEFAULT_OUTPUT_PATH) -> dict[str, Any]:
    """Fetch live yfinance data, classify USA & GPW regimes, and optionally save JSON."""
    now_utc = datetime.now(timezone.utc)
    now_pl = now_utc.astimezone(WARSAW_TZ)
    today_str = now_pl.strftime("%Y-%m-%d")

    logger.info("Pobieram historię 400 dni dla ^GSPC, GPW (%s), ^VIX, ^TNX...", GPW_PRIMARY_TICKER)
    sp500_s = fetch_close_series("^GSPC", period="400d")
    vix_s = fetch_close_series("^VIX", period="400d")
    tnx_s = fetch_close_series("^TNX", period="400d")

    gpw_ticker_used = GPW_PRIMARY_TICKER
    gpw_label = "Beta ETF WIG20TR (proxy GPW w PLN)"
    gpw_s = fetch_close_series(GPW_PRIMARY_TICKER, period="400d")
    if gpw_s is None or len(gpw_s) < 200:
        logger.warning("Brak pełnej historii %s — przełączam na fallback %s.", GPW_PRIMARY_TICKER, GPW_FALLBACK_TICKER)
        gpw_ticker_used = GPW_FALLBACK_TICKER
        gpw_label = "iShares MSCI Poland ETF (fallback GPW w USD)"
        gpw_s = fetch_close_series(GPW_FALLBACK_TICKER, period="400d")

    if sp500_s is None or gpw_s is None or vix_s is None or tnx_s is None:
        raise RuntimeError("Nie udało się pobrać wymaganych serii z yfinance (^GSPC, GPW, ^VIX, ^TNX).")

    sp500_m = compute_index_metrics(sp500_s, "^GSPC", "S&P 500")
    gpw_m = compute_index_metrics(gpw_s, gpw_ticker_used, gpw_label)
    vix_m = compute_vix_metrics(vix_s, "^VIX")
    tnx_m = compute_us10y_metrics(tnx_s, "^TNX")
    wig_spot = fetch_spot_snapshot(GPW_SPOT_TICKER)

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
        "classification": {
            "USA": us_cls,
            "GPW": gpw_cls,
        },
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

    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        logger.info("[OK] Zapisano reżim rynkowy do %s", output_path)

    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Market Regime Detector (GPW + USA).")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Ścieżka zapisu pliku market_regime.json (domyślnie data/market_regime.json).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Wypisz pełny JSON na stdout.",
    )
    args = parser.parse_args()

    try:
        payload = detect_market_regime(output_path=args.output)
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
        f"  GPW ({payload['regime_gpw']}, {payload['classification']['GPW']['score']}/100): "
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
