#!/usr/bin/env python3
"""Agent 0 (Macro) data collector: live rates, FX, commodities, and equity benchmarks.

Fetches key macro indicators for GPW & NYSE/Nasdaq sector context:
- Bond yields: US 10Y (^TNX) + optional Poland 10Y via Stooq (10ply.b)
- FX (GPW exporters/importers): EUR/PLN, USD/PLN
- Commodities & Energy: Brent Crude (BZ=F), Natural Gas (NG=F), Copper (HG=F), Gold (GC=F)
- Equity & Volatility regime: S&P 500 (^GSPC), Nasdaq 100 (^NDX), WIG20 / EPOL, VIX (^VIX)

Saves structured snapshot to `data/macro_context.json` for `agents/0_macro.md`.
"""

from __future__ import annotations

import csv
import io
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("macro_context")

MACRO_TICKERS: list[dict[str, Any]] = [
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


def _fetch_yfinance_series(spec: dict[str, Any]) -> dict[str, Any] | None:
    try:
        hist = yf.Ticker(spec["ticker"]).history(period="2mo", auto_adjust=True)
        if hist is None or hist.empty or "Close" not in hist.columns:
            return None
        closes = hist["Close"].dropna()
        if closes.empty:
            return None

        last_val = float(closes.iloc[-1])
        last_ts = closes.index[-1]
        date_str = last_ts.strftime("%Y-%m-%d") if hasattr(last_ts, "strftime") else str(last_ts)[:10]

        val_5d = float(closes.iloc[-6]) if len(closes) >= 6 else float(closes.iloc[0])
        target_30d = last_ts - pd.Timedelta(days=30)
        older = closes.loc[closes.index <= target_30d]
        val_30d = float(older.iloc[-1]) if not older.empty else float(closes.iloc[0])

        entry: dict[str, Any] = {
            "ticker": spec["ticker"],
            "label": spec["label"],
            "group": spec["group"],
            "last": round(last_val, 3),
            "date": date_str,
        }
        if spec.get("is_yield"):
            entry["change_5d_bps"] = round((last_val - val_5d) * 100.0, 1)
            entry["change_30d_bps"] = round((last_val - val_30d) * 100.0, 1)
        else:
            entry["change_5d_pct"] = round(((last_val - val_5d) / val_5d) * 100.0, 2) if val_5d else None
            entry["change_30d_pct"] = round(((last_val - val_30d) / val_30d) * 100.0, 2) if val_30d else None
        return entry
    except Exception as exc:
        logger.debug("Macro fetch failed for %s: %s", spec["ticker"], exc)
        return None


def _fetch_pl10y_stooq(timeout: int = 4) -> dict[str, Any] | None:
    """Optional Polish 10Y bond yield from Stooq (works on PL IP; skips quickly if blocked)."""
    try:
        resp = requests.get(
            "https://stooq.pl/q/d/l/?s=10ply.b&i=d",
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        resp.raise_for_status()
        rows = [r for r in csv.DictReader(io.StringIO(resp.text)) if r.get("Zamkniecie") or r.get("Close")]
        if len(rows) < 2:
            return None
        key = "Zamkniecie" if "Zamkniecie" in rows[-1] else "Close"
        date_key = "Data" if "Data" in rows[-1] else "Date"
        last_val = float(rows[-1][key])
        val_5d = float(rows[-6][key]) if len(rows) >= 6 else float(rows[0][key])
        val_30d = float(rows[-22][key]) if len(rows) >= 22 else float(rows[0][key])
        return {
            "ticker": "10PLY.B",
            "label": "Polskie obligacje 10Y (%)",
            "group": "rates",
            "last": round(last_val, 3),
            "date": rows[-1].get(date_key),
            "change_5d_bps": round((last_val - val_5d) * 100.0, 1),
            "change_30d_bps": round((last_val - val_30d) * 100.0, 1),
        }
    except Exception:
        return None


def derive_sector_implications(indicators: dict[str, dict[str, Any]]) -> list[str]:
    """Generate concise, deterministic sector tailwind/headwind signals from live macro data."""
    signals: list[str] = []

    us10y = indicators.get("us10y")
    if us10y:
        y = us10y["last"]
        chg30 = us10y.get("change_30d_bps") or 0.0
        if y >= 4.5 and chg30 >= 15:
            signals.append(
                f"STOPY USA (US10Y {y:.2f}%, {chg30:+.0f} pb/30d): silny wiatr w oczy dla REIT-ów, "
                "zadłużonych spółek dywidendowych i długoterminowego growth."
            )
        elif y >= 4.5:
            signals.append(
                f"STOPY USA (US10Y {y:.2f}%, {chg30:+.0f} pb/30d): podwyższony koszt kapitału — "
                "premiowane spółki z niskim długiem i silnym FCF."
            )
        elif chg30 <= -15:
            signals.append(
                f"STOPY USA (US10Y {y:.2f}%, {chg30:+.0f} pb/30d): spadające rentowności wspierają "
                "REIT-y, deweloperów oraz wyceny spółek wzrostowych."
            )
        else:
            signals.append(
                f"STOPY USA (US10Y {y:.2f}%, {chg30:+.0f} pb/30d): neutralne otoczenie rentowności."
            )

    eurpln = indicators.get("eurpln")
    usdpln = indicators.get("usdpln")
    if eurpln or usdpln:
        e_chg = (eurpln or {}).get("change_30d_pct") or 0.0
        u_chg = (usdpln or {}).get("change_30d_pct") or 0.0
        e_val = (eurpln or {}).get("last")
        u_val = (usdpln or {}).get("last")
        if e_chg <= -1.5 or u_chg <= -1.5:
            stance = "mocny PLN — wiatr w oczy dla eksporterów GPW (IT, gaming, przemysł), korzystny dla importerów (handel/odzież)."
        elif e_chg >= 1.5 or u_chg >= 1.5:
            stance = "słabszy PLN — wiatr w żagle dla eksporterów GPW rozliczających się w EUR/USD."
        else:
            stance = "stabilny kurs PLN — ograniczony wpływ walutowy na wyniki eksporterów i importerów GPW."
        signals.append(
            f"WALUTY GPW (EUR/PLN {e_val} [{e_chg:+.1f}%/30d], USD/PLN {u_val} [{u_chg:+.1f}%/30d]): {stance}"
        )

    brent = indicators.get("brent")
    copper = indicators.get("copper")
    if brent or copper:
        b_txt = f"Brent ${brent['last']:.1f} ({brent.get('change_30d_pct', 0):+.1f}%/30d)" if brent else ""
        c_txt = f"Miedź ${copper['last']:.2f} ({copper.get('change_30d_pct', 0):+.1f}%/30d)" if copper else ""
        parts = [p for p in (b_txt, c_txt) if p]
        extra = []
        if brent and (brent.get("change_30d_pct") or 0) >= 8:
            extra.append("droższa ropa wspiera spółki paliwowe, ale ściska marże chemii/transportu")
        elif brent and (brent.get("change_30d_pct") or 0) <= -8:
            extra.append("tańsza ropa obniża koszty energii/chemii, ale ciąży wydobyciu")
        if copper and (copper.get("change_30d_pct") or 0) >= 5:
            extra.append("rosnąca miedź wspiera KGHM i przemysł surowcowy")
        elif copper and (copper.get("change_30d_pct") or 0) <= -5:
            extra.append("spadek miedzi to sygnał ostrzegawczy dla KGHM i cyklicznego przemysłu")
        detail = "; ".join(extra) if extra else "umiarkowane ruchy surowcowe"
        signals.append(f"SUROWCE ({', '.join(parts)}): {detail}.")

    vix = indicators.get("vix")
    if vix:
        v = vix["last"]
        regime = "spokojny rynek (risk-on)" if v < 16 else ("podwyższona ostrożność" if v < 24 else "stres rynkowy (risk-off)")
        signals.append(f"ZMIENNOŚĆ (VIX {v:.2f}): {regime}.")

    return signals


def collect_macro_context(
    save_path: Path | None = None,
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Fetch all macro benchmarks via data_provider, compute sector implications, and save to SQLite cache."""
    import data_provider
    import db as komitet_db

    raw = data_provider.get_macro(use_cache=use_cache, db_path=db_path)
    indicators = raw.get("indicators") or {}
    payload = {
        "generated_at_utc": raw.get("generated_at_utc"),
        "generated_at_warsaw": raw.get("generated_at_warsaw"),
        "indicators": indicators,
        "pl10y_available": bool(raw.get("pl10y_available")),
        "sector_implications": derive_sector_implications(indicators),
    }

    komitet_db.set_cache(
        ticker="__MACRO__",
        cache_type="macro_snapshot",
        source="macro_context",
        payload=payload,
        db_path=db_path,
    )
    if save_path is not None:
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info(
        "Saved macro context (%d indicators) to SQLite (`price_cache:macro_snapshot`) | PROCESSED_COUNT=%d",
        len(indicators),
        len(indicators),
    )
    return payload


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Agent 0 Macro context collector (data_provider + SQLite).")
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db.")
    parser.add_argument("--no-cache", action="store_true", help="Bypass daily SQLite price_cache.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON export path.")
    args = parser.parse_args()

    payload = collect_macro_context(save_path=args.output, use_cache=not args.no_cache, db_path=args.db)
    for line in payload["sector_implications"]:
        logger.info("  * %s", line)


if __name__ == "__main__":
    main()
