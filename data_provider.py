#!/usr/bin/env python3
"""Unified Market Data Provider (Stooq for GPW + yfinance + SQLite daily price_cache).

Public interface:
  - get_ohlcv(ticker, period_days=250, use_cache=True, db_path=None, min_rows=1)
  - get_latest_price(ticker, use_cache=True, db_path=None)
  - get_fundamentals(ticker, use_cache=True, db_path=None)
  - get_macro(use_cache=True, db_path=None)

Routing rules:
  - GPW tickers (`*.WA`, `WIG`, `WIG20`): tries Stooq daily CSV first
    (`https://stooq.pl/q/d/l/?s=<symbol>&i=d`, mapping e.g. `MUR.WA` -> `mur`, `WIG.WA` -> `wig`).
    On HTTP error, timeout, empty data, or non-CSV/HTML anti-bot response, automatically falls
    back to `yfinance` (and for `WIG.WA` SMA200 when `min_rows >= 200`, falls back to
    `ETFBW20TR.WA` / `EPOL`).
  - NYSE/Nasdaq & macro (`^GSPC`, `^VIX`, `^TNX`, `USDPLN=X`, etc.): uses `yfinance` directly.
  - All successful fetches are cached per-day in SQLite table `price_cache` (`data/komitet.db`)
    so downstream scripts on the same day avoid duplicate network calls. Pass `use_cache=False`
    (CLI `--no-cache`) to force fresh downloads.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

import db

WARSAW_TZ = ZoneInfo("Europe/Warsaw")
STOOQ_CSV_URL = "https://stooq.pl/q/d/l/?s={symbol}&i=d"
DEFAULT_STOOQ_TIMEOUT = 4
DEFAULT_OHLCV_MAX_ROWS = 400

MACRO_SPECS: list[dict[str, Any]] = [
    {"key": "us10y", "ticker": "^TNX", "label": "US 10Y Treasury Yield (%)", "is_yield": True, "group": "rates"},
    {"key": "eurpln", "ticker": "EURPLN=X", "label": "EUR/PLN", "is_yield": False, "group": "fx"},
    {"key": "usdpln", "ticker": "USDPLN=X", "label": "USD/PLN", "is_yield": False, "group": "fx"},
    {"key": "brent", "ticker": "BZ=F", "label": "Ropa Brent (USD/bbl)", "is_yield": False, "group": "commodities"},
    {"key": "natgas", "ticker": "NG=F", "label": "Gaz ziemny Henry Hub (USD)", "is_yield": False, "group": "commodities"},
    {"key": "copper", "ticker": "HG=F", "label": "Miedź COMEX (USD/lb)", "is_yield": False, "group": "commodities"},
    {"key": "gold", "ticker": "GC=F", "label": "Złoto (USD/oz)", "is_yield": False, "group": "commodities"},
    {"key": "sp500", "ticker": "^GSPC", "label": "S&P 500", "is_yield": False, "group": "equities"},
    {"key": "nasdaq100", "ticker": "^NDX", "label": "Nasdaq 100", "is_yield": False, "group": "equities"},
    {"key": "epol", "ticker": "EPOL", "label": "iShares MSCI Poland ETF (proxy GPW)", "is_yield": False, "group": "equities"},
    {"key": "vix", "ticker": "^VIX", "label": "VIX (indeks strachu)", "is_yield": False, "group": "sentiment"},
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("data_provider")


def is_gpw_ticker(ticker: str) -> bool:
    t = ticker.strip().upper()
    return t.endswith(".WA") or t in {"WIG", "WIG20", "MWIG40", "SWIG80"}


def infer_currency(ticker: str, market: str | None = None) -> str:
    m = (market or "").strip().upper()
    if m == "GPW" or is_gpw_ticker(ticker):
        return "PLN"
    return "USD"


def map_gpw_to_stooq(ticker: str) -> str:
    """Map Yahoo Finance GPW ticker to Stooq lowercase symbol (e.g. MUR.WA -> mur, WIG.WA -> wig)."""
    t = ticker.strip().upper()
    if t.endswith(".WA"):
        t = t[:-3]
    return t.lower()


def fetch_stooq_csv(symbol: str, timeout: int = DEFAULT_STOOQ_TIMEOUT) -> list[dict[str, Any]] | None:
    """Fetch daily OHLCV CSV from Stooq. Rejects HTML/anti-bot/empty responses cleanly."""
    url = STOOQ_CSV_URL.format(symbol=symbol.strip().lower())
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; gpw-nyse-komitet/6.0)"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            logger.debug("Stooq HTTP %s dla %s", resp.status_code, symbol)
            return None
        text = resp.text.strip()
        if not text or text.startswith("<") or "brak danych" in text.lower() or "no data" in text.lower():
            logger.debug("Stooq zwrócił nie-CSV lub brak danych dla %s (fallback na yfinance).", symbol)
            return None

        first_line = text.splitlines()[0].strip().lower()
        if not (first_line.startswith("date,") or first_line.startswith("data,")):
            logger.debug("Stooq nieznany nagłówek CSV dla %s: %s", symbol, first_line[:60])
            return None

        reader = csv.DictReader(io.StringIO(text))
        rows: list[dict[str, Any]] = []
        for raw in reader:
            d_val = (raw.get("Date") or raw.get("Data") or "").strip()
            c_val = raw.get("Close") or raw.get("Zamkniecie")
            if not d_val or not c_val:
                continue
            try:
                close_f = float(c_val)
                open_f = float(raw.get("Open") or raw.get("Otwarcie") or close_f)
                high_f = float(raw.get("High") or raw.get("Najwyzszy") or close_f)
                low_f = float(raw.get("Low") or raw.get("Najnizszy") or close_f)
                vol_raw = raw.get("Volume") or raw.get("Wolumen") or 0
                vol_f = float(vol_raw) if vol_raw not in ("", None) else 0.0
            except ValueError:
                continue
            rows.append(
                {
                    "date": d_val[:10],
                    "open": round(open_f, 4),
                    "high": round(high_f, 4),
                    "low": round(low_f, 4),
                    "close": round(close_f, 4),
                    "volume": round(vol_f, 2),
                }
            )

        rows.sort(key=lambda r: r["date"])
        return rows if rows else None
    except Exception as exc:
        logger.debug("Błąd Stooq dla %s: %s", symbol, exc)
        return None


def _fetch_yfinance_ohlcv(ticker: str, period: str = "400d", retries: int = 3) -> list[dict[str, Any]] | None:
    """Fetch daily OHLCV rows via yfinance with retry backoff."""
    for attempt in range(retries):
        try:
            hist = yf.Ticker(ticker).history(period=period, auto_adjust=True)
            if hist is not None and not hist.empty and "Close" in hist.columns:
                rows: list[dict[str, Any]] = []
                for ts, row in hist.iterrows():
                    c_val = row.get("Close")
                    if pd.isna(c_val):
                        continue
                    d_str = ts.strftime("%Y-%m-%d") if hasattr(ts, "strftime") else str(ts)[:10]
                    o_val = row.get("Open")
                    h_val = row.get("High")
                    l_val = row.get("Low")
                    v_val = row.get("Volume")
                    close_f = float(c_val)
                    rows.append(
                        {
                            "date": d_str,
                            "open": round(float(o_val) if pd.notna(o_val) else close_f, 4),
                            "high": round(float(h_val) if pd.notna(h_val) else close_f, 4),
                            "low": round(float(l_val) if pd.notna(l_val) else close_f, 4),
                            "close": round(close_f, 4),
                            "volume": round(float(v_val) if pd.notna(v_val) else 0.0, 2),
                        }
                    )
                if rows:
                    rows.sort(key=lambda r: r["date"])
                    return rows
        except Exception as exc:
            logger.warning("Błąd yfinance OHLCV dla %s (próba %d/%d): %s", ticker, attempt + 1, retries, exc)
        if attempt < retries - 1:
            time.sleep(1.5)
    return None


def _summarize_ohlcv(
    ticker: str,
    rows: list[dict[str, Any]],
    source: str,
    proxy_ticker: str | None = None,
) -> dict[str, Any]:
    """Attach standard derived stats (SMA200, 52w high/low, 30d change) to OHLCV rows."""
    trimmed = rows[-DEFAULT_OHLCV_MAX_ROWS:] if len(rows) > DEFAULT_OHLCV_MAX_ROWS else rows
    closes = [float(r["close"]) for r in trimmed]
    dates = [r["date"] for r in trimmed]

    latest_close = closes[-1]
    latest_date = dates[-1]
    sma200 = round(sum(closes[-200:]) / 200.0, 4) if len(closes) >= 200 else None
    vs_sma200_pct = round(((latest_close / sma200) - 1.0) * 100.0, 2) if sma200 else None

    win_52w = closes[-252:]
    high_52w = round(max(win_52w), 4)
    low_52w = round(min(win_52w), 4)
    drawdown_52w_pct = round(((latest_close / high_52w) - 1.0) * 100.0, 2) if high_52w else None

    # 30-calendar-day lookback
    latest_dt = datetime.strptime(latest_date, "%Y-%m-%d").date()
    val_30d = closes[0]
    for d_str, c_val in reversed(list(zip(dates, closes))):
        d_obj = datetime.strptime(d_str, "%Y-%m-%d").date()
        if (latest_dt - d_obj).days >= 30:
            val_30d = c_val
            break
    change_30d_pct = round(((latest_close / val_30d) - 1.0) * 100.0, 2) if val_30d else None
    change_30d_bps = round((latest_close - val_30d) * 100.0, 1)

    val_5d = closes[-6] if len(closes) >= 6 else closes[0]
    change_5d_pct = round(((latest_close / val_5d) - 1.0) * 100.0, 2) if val_5d else None
    change_5d_bps = round((latest_close - val_5d) * 100.0, 1)

    return {
        "ticker": ticker.strip().upper(),
        "proxy_ticker": proxy_ticker,
        "currency": infer_currency(proxy_ticker or ticker),
        "source": source,
        "row_count": len(trimmed),
        "latest_date": latest_date,
        "latest_close": round(latest_close, 4),
        "sma200": sma200,
        "vs_sma200_pct": vs_sma200_pct,
        "high_52w": high_52w,
        "low_52w": low_52w,
        "drawdown_52w_pct": drawdown_52w_pct,
        "change_5d_pct": change_5d_pct,
        "change_5d_bps": change_5d_bps,
        "change_30d_pct": change_30d_pct,
        "change_30d_bps": change_30d_bps,
        "rows": trimmed,
    }


def to_close_series(ohlcv: dict[str, Any]) -> pd.Series:
    """Convert a `get_ohlcv()` payload into a DatetimeIndex pandas Series of closing prices."""
    rows = ohlcv.get("rows") or []
    if not rows:
        return pd.Series(dtype=float)
    idx = pd.to_datetime([r["date"] for r in rows])
    vals = [float(r["close"]) for r in rows]
    return pd.Series(vals, index=idx, name="Close")


def get_ohlcv(
    ticker: str,
    period_days: int = 250,
    use_cache: bool = True,
    db_path: Path | str | None = None,
    min_rows: int = 1,
) -> dict[str, Any] | None:
    """Fetch daily OHLCV with GPW Stooq-first routing, yfinance fallback, and daily SQLite cache."""
    t_up = ticker.strip().upper()
    cache_key_type = "ohlcv_full" if min_rows >= 200 else "ohlcv"

    if use_cache:
        cached = db.get_cache(t_up, cache_key_type, db_path=db_path)
        if cached and isinstance(cached.get("payload"), dict):
            payload = cached["payload"]
            if int(payload.get("row_count") or 0) >= min_rows:
                return payload
        if cache_key_type == "ohlcv":
            # Also reuse ohlcv_full if already fetched today
            cached_full = db.get_cache(t_up, "ohlcv_full", db_path=db_path)
            if cached_full and isinstance(cached_full.get("payload"), dict):
                return cached_full["payload"]

    rows: list[dict[str, Any]] | None = None
    source = "yfinance"
    proxy_ticker: str | None = None

    if is_gpw_ticker(t_up):
        stooq_sym = map_gpw_to_stooq(t_up)
        rows = fetch_stooq_csv(stooq_sym)
        if rows and len(rows) >= min_rows:
            source = "stooq"
        else:
            # Automatic fallback to yfinance
            yf_period = "400d" if period_days >= 180 or min_rows >= 200 else "6mo"
            rows = _fetch_yfinance_ohlcv(t_up, period=yf_period)
            source = "yfinance_fallback"
            # Special GPW broad index fallback when Yahoo only has 1-row spot for WIG.WA / WIG20.WA
            if (not rows or len(rows) < min_rows) and t_up in {"WIG.WA", "WIG", "WIG20.WA", "WIG20"} and min_rows >= 200:
                for proxy in ("ETFBW20TR.WA", "EPOL"):
                    proxy_rows = _fetch_yfinance_ohlcv(proxy, period="400d")
                    if proxy_rows and len(proxy_rows) >= min_rows:
                        rows = proxy_rows
                        proxy_ticker = proxy
                        source = f"yfinance_fallback:{proxy}"
                        break
    else:
        yf_period = "400d" if period_days >= 180 or min_rows >= 200 else "6mo"
        rows = _fetch_yfinance_ohlcv(t_up, period=yf_period)
        source = "yfinance"

    if not rows or len(rows) < min_rows:
        return None

    payload = _summarize_ohlcv(t_up, rows, source=source, proxy_ticker=proxy_ticker)
    db.set_cache(t_up, cache_key_type, source=source, payload=payload, db_path=db_path)
    return payload


def get_latest_price(
    ticker: str,
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Get latest close/market price + currency with daily SQLite cache (Stooq-first for GPW)."""
    t_up = ticker.strip().upper()
    if use_cache:
        cached = db.get_cache(t_up, "latest_price", db_path=db_path)
        if cached and isinstance(cached.get("payload"), dict):
            return cached["payload"]
        # Reuse today's OHLCV if already cached
        for ctype in ("ohlcv", "ohlcv_full"):
            c_ohlcv = db.get_cache(t_up, ctype, db_path=db_path)
            if c_ohlcv and isinstance(c_ohlcv.get("payload"), dict):
                p = c_ohlcv["payload"]
                if p.get("latest_close") is not None:
                    result = {
                        "ticker": t_up,
                        "price": round(float(p["latest_close"]), 4),
                        "currency": p.get("currency") or infer_currency(t_up),
                        "date": p.get("latest_date") or db.today_warsaw_str(),
                        "source": p.get("source") or c_ohlcv.get("source") or "cache",
                    }
                    db.set_cache(t_up, "latest_price", source=result["source"], payload=result, db_path=db_path)
                    return result

    ohlcv = get_ohlcv(t_up, period_days=60, use_cache=use_cache, db_path=db_path, min_rows=1)
    if ohlcv and ohlcv.get("latest_close") is not None:
        result = {
            "ticker": t_up,
            "price": round(float(ohlcv["latest_close"]), 4),
            "currency": ohlcv.get("currency") or infer_currency(t_up),
            "date": ohlcv.get("latest_date") or db.today_warsaw_str(),
            "source": ohlcv["source"],
        }
        db.set_cache(t_up, "latest_price", source=result["source"], payload=result, db_path=db_path)
        return result

    # Final fallback: yfinance .info regularMarketPrice
    info = get_fundamentals(t_up, use_cache=use_cache, db_path=db_path) or {}
    raw_p = info.get("regularMarketPrice") or info.get("currentPrice") or info.get("previousClose")
    if raw_p is None:
        return None
    result = {
        "ticker": t_up,
        "price": round(float(raw_p), 4),
        "currency": str(info.get("currency") or infer_currency(t_up)).upper(),
        "date": db.today_warsaw_str(),
        "source": "yfinance_info",
    }
    db.set_cache(t_up, "latest_price", source=result["source"], payload=result, db_path=db_path)
    return result


def _sanitize_json_dict(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        if v is None or isinstance(v, (bool, int, float, str)):
            out[k] = v
        elif isinstance(v, (list, dict)):
            try:
                json.dumps(v)
                out[k] = v
            except TypeError:
                pass
    return out


def get_fundamentals(
    ticker: str,
    use_cache: bool = True,
    db_path: Path | str | None = None,
    retries: int = 3,
) -> dict[str, Any]:
    """Fetch yfinance fundamental info dict with daily SQLite cache and retry backoff."""
    t_up = ticker.strip().upper()
    if use_cache:
        cached = db.get_cache(t_up, "fundamentals", db_path=db_path)
        if cached and isinstance(cached.get("payload"), dict):
            return cached["payload"]

    info: dict[str, Any] = {}
    for attempt in range(retries):
        try:
            raw = yf.Ticker(t_up).info or {}
            if raw:
                info = _sanitize_json_dict(raw)
                break
        except Exception as exc:
            logger.warning("Błąd yfinance fundamentals dla %s (próba %d/%d): %s", t_up, attempt + 1, retries, exc)
        if attempt < retries - 1:
            time.sleep(1.5)

    if info:
        db.set_cache(t_up, "fundamentals", source="yfinance", payload=info, db_path=db_path)
    return info


def get_macro(
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Fetch full macro indicators snapshot (yfinance + optional Stooq PL10Y) with daily cache."""
    if use_cache:
        cached = db.get_cache("__MACRO__", "macro_snapshot", db_path=db_path)
        if cached and isinstance(cached.get("payload"), dict):
            return cached["payload"]

    now_utc = datetime.now(timezone.utc)
    now_pl = now_utc.astimezone(WARSAW_TZ)

    indicators: dict[str, dict[str, Any]] = {}
    for spec in MACRO_SPECS:
        ohlcv = get_ohlcv(spec["ticker"], period_days=60, use_cache=use_cache, db_path=db_path, min_rows=1)
        if not ohlcv:
            continue
        entry: dict[str, Any] = {
            "ticker": spec["ticker"],
            "label": spec["label"],
            "group": spec["group"],
            "last": round(float(ohlcv["latest_close"]), 3),
            "date": ohlcv["latest_date"],
            "source": ohlcv["source"],
        }
        if spec.get("is_yield"):
            entry["change_5d_bps"] = ohlcv["change_5d_bps"]
            entry["change_30d_bps"] = ohlcv["change_30d_bps"]
        else:
            entry["change_5d_pct"] = ohlcv["change_5d_pct"]
            entry["change_30d_pct"] = ohlcv["change_30d_pct"]
        indicators[spec["key"]] = entry

    # Optional PL10Y from Stooq (gracefully skipped if unreachable / anti-bot HTML)
    pl10y_rows = fetch_stooq_csv("10ply.b", timeout=3)
    if pl10y_rows and len(pl10y_rows) >= 2:
        pl_sum = _summarize_ohlcv("10PLY.B", pl10y_rows, source="stooq")
        indicators["pl10y"] = {
            "ticker": "10PLY.B",
            "label": "Polskie obligacje 10Y (%)",
            "group": "rates",
            "last": round(float(pl_sum["latest_close"]), 3),
            "date": pl_sum["latest_date"],
            "change_5d_bps": pl_sum["change_5d_bps"],
            "change_30d_bps": pl_sum["change_30d_bps"],
            "source": "stooq",
        }

    payload = {
        "generated_at_utc": now_utc.isoformat(),
        "generated_at_warsaw": now_pl.strftime("%Y-%m-%d %H:%M %Z"),
        "pl10y_available": "pl10y" in indicators,
        "indicators": indicators,
    }
    db.set_cache("__MACRO__", "macro_snapshot", source="data_provider", payload=payload, db_path=db_path)
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Unified data provider CLI (Stooq GPW + yfinance + SQLite cache).")
    parser.add_argument("--price", metavar="TICKER", help="Get latest price for ticker.")
    parser.add_argument("--ohlcv", metavar="TICKER", help="Get OHLCV summary for ticker.")
    parser.add_argument("--macro", action="store_true", help="Fetch macro snapshot.")
    parser.add_argument("--no-cache", action="store_true", help="Bypass daily SQLite price_cache.")
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db.")
    args = parser.parse_args()

    use_cache = not args.no_cache
    if args.price:
        print(json.dumps(get_latest_price(args.price, use_cache=use_cache, db_path=args.db), ensure_ascii=False, indent=2))
    elif args.ohlcv:
        res = get_ohlcv(args.ohlcv, use_cache=use_cache, db_path=args.db)
        if res:
            res_summary = {k: v for k, v in res.items() if k != "rows"}
            print(json.dumps(res_summary, ensure_ascii=False, indent=2))
        else:
            print("null")
    elif args.macro:
        print(json.dumps(get_macro(use_cache=use_cache, db_path=args.db), ensure_ascii=False, indent=2))
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
