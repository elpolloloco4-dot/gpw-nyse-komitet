#!/usr/bin/env python3
"""Sell-Side Monitor (Strażnik Tezy) for owned portfolio & thesis-tagged watchlist stocks.

Monitors all:
  1. Active positions in `data/paper_portfolio.json` (status != 'closed')
  2. Watchlist stocks in `watchlist.json` that have a `thesis` field or `held: true`

For each monitored stock, runs automated thesis-invalidation checks:
  - 3 consecutive quarters of declining Gross Margin or Operating Margin
  - Sudden debt spike (> +25% QoQ or > +35% YoY) or high D/E (> 1.5x for non-banks)
  - Dividend cut (> 10% drop in latest regular payout vs prior year)
  - Fresh quarterly report (last 14 days) or material news/ESPI/8-K headlines

Saves structured diagnostics to `data/thesis_monitor.json` for `agents/6_sell_monitor.md`.

CLI usage:
    python thesis_monitor.py
    python thesis_monitor.py --set-thesis NVDA --thesis "Dominacja AI i marża brutto >70%" --triggers "marża brutto <68%; ograniczenie popytu hyperscalerów"
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yfinance as yf

import earnings_guard
import enrichment

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_WATCHLIST_PATH = ROOT_DIR / "watchlist.json"
DEFAULT_PORTFOLIO_PATH = ROOT_DIR / "data" / "paper_portfolio.json"
DEFAULT_OUTPUT_PATH = ROOT_DIR / "data" / "thesis_monitor.json"

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("thesis_monitor")


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        return float(val)
    except (ValueError, TypeError):
        return None


def _row_series(df: pd.DataFrame | None, keys: tuple[str, ...]) -> list[float]:
    """Return ordered float values (most recent quarter first) for first matching index row."""
    if df is None or df.empty:
        return []
    for k in keys:
        if k in df.index:
            s = df.loc[k]
            if isinstance(s, pd.DataFrame):
                s = s.iloc[0]
            vals: list[float] = []
            for v in s.values:
                fv = _safe_float(v)
                if fv is not None:
                    vals.append(fv)
            if vals:
                return vals
    return []


def check_quarterly_margin_erosion(q_income: pd.DataFrame | None) -> dict[str, Any]:
    """Check if Gross Margin or Operating Margin fell for 3 consecutive quarters (4 data points)."""
    rev = _row_series(q_income, ("Total Revenue", "Operating Revenue"))
    gp = _row_series(q_income, ("Gross Profit",))
    op = _row_series(q_income, ("Operating Income", "Total Operating Income As Reported", "EBIT"))

    def compute_margins(num: list[float], den: list[float]) -> list[float]:
        n = min(len(num), len(den), 4)
        margins: list[float] = []
        for i in range(n):
            if den[i] and den[i] > 0:
                margins.append(round((num[i] / den[i]) * 100.0, 2))
        return margins

    gross_margins = compute_margins(gp, rev)
    op_margins = compute_margins(op, rev)

    def is_3q_decline(m: list[float]) -> bool:
        # m[0] is latest quarter, m[3] is 3 quarters earlier -> m[0] < m[1] < m[2] < m[3]
        return len(m) >= 4 and (m[0] < m[1] < m[2] < m[3])

    gross_3q_drop = is_3q_decline(gross_margins)
    op_3q_drop = is_3q_decline(op_margins)
    return {
        "gross_margins_4q_pct": gross_margins,
        "operating_margins_4q_pct": op_margins,
        "gross_margin_decline_3q": gross_3q_drop,
        "operating_margin_decline_3q": op_3q_drop,
        "triggered": gross_3q_drop or op_3q_drop,
    }


def check_debt_spike(q_balance: pd.DataFrame | None, info: dict[str, Any]) -> dict[str, Any]:
    """Detect sudden QoQ (>+25%) or YoY (>+35%) spike in Total Debt or elevated D/E."""
    debts = _row_series(q_balance, ("Total Debt", "Long Term Debt And Capital Lease Obligation"))
    qoq_pct: float | None = None
    yoy_pct: float | None = None
    flags: list[str] = []

    if len(debts) >= 2 and debts[1] > 0:
        qoq_pct = round(((debts[0] - debts[1]) / debts[1]) * 100.0, 1)
        if qoq_pct >= 25.0:
            flags.append(f"nagły wzrost długu k/k o +{qoq_pct:.1f}%")
    if len(debts) >= 5 and debts[4] > 0:
        yoy_pct = round(((debts[0] - debts[4]) / debts[4]) * 100.0, 1)
        if yoy_pct >= 35.0:
            flags.append(f"wzrost długu r/r o +{yoy_pct:.1f}%")

    sector = (info.get("sector") or "").lower()
    raw_de = _safe_float(info.get("debtToEquity"))
    de_ratio = round(raw_de / 100.0, 2) if raw_de is not None and raw_de >= 0 else None
    if de_ratio is not None and de_ratio > 1.5 and "financial" not in sector:
        flags.append(f"wysokie zadłużenie D/E = {de_ratio:.2f}x (> 1.5x)")

    return {
        "latest_total_debt_mln": round(debts[0] / 1e6, 1) if debts else None,
        "debt_qoq_change_pct": qoq_pct,
        "debt_yoy_change_pct": yoy_pct,
        "debt_to_equity": de_ratio,
        "flags": flags,
        "triggered": bool(flags),
    }


def check_dividend_cut(dividends: pd.Series | None) -> dict[str, Any]:
    """Detect a >10% dividend cut comparing latest payout vs previous year's payout."""
    if dividends is None or dividends.empty:
        return {"has_dividends": False, "dividend_cut_detected": False, "change_pct": None}

    clean = dividends.dropna()
    clean = clean[clean > 0]
    if len(clean) < 2:
        return {
            "has_dividends": len(clean) > 0,
            "latest_dividend": round(float(clean.iloc[-1]), 4) if len(clean) == 1 else None,
            "dividend_cut_detected": False,
            "change_pct": None,
        }

    latest_val = float(clean.iloc[-1])
    latest_ts = clean.index[-1]

    # Compare against closest payment ~12 months ago if quarterly (>=4 payments), else previous payment
    prev_val = float(clean.iloc[-2])
    if len(clean) >= 5:
        target = latest_ts - pd.Timedelta(days=330)
        older = clean.loc[clean.index <= target]
        if not older.empty:
            prev_val = float(older.iloc[-1])

    change_pct = round(((latest_val - prev_val) / prev_val) * 100.0, 1) if prev_val > 0 else None
    cut = change_pct is not None and change_pct <= -10.0

    return {
        "has_dividends": True,
        "latest_dividend": round(latest_val, 4),
        "latest_dividend_date": str(latest_ts)[:10],
        "reference_prior_dividend": round(prev_val, 4),
        "change_pct": change_pct,
        "dividend_cut_detected": cut,
    }


def fetch_recent_material_news(ticker: str, name: str, market: str, max_items: int = 4) -> list[dict[str, str]]:
    """Fetch recent 14-day ESPI/SEC/earnings headlines for Sell-Side Monitor verification."""
    if market == "GPW":
        search_name = enrichment._clean_gpw_company_name(name, ticker)
        query = f'"{search_name}" (ESPI OR wyniki OR dywidenda OR zadłużenie OR ostrzeżenie) when:14d'
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=pl&gl=PL&ceid=PL:pl"
        token = search_name.split()[0].lower()
    else:
        base_t = ticker.upper()
        query = f'"{base_t}" (earnings OR dividend OR guidance OR "8-K" OR "10-Q" OR downgrade) when:14d'
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
        token = base_t.lower()

    items: list[dict[str, str]] = []
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=7)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        for el in root.findall(".//item")[: max_items * 2]:
            title = (el.findtext("title") or "").strip()
            link = (el.findtext("link") or "").strip()
            pub = (el.findtext("pubDate") or "").strip()
            if title and (token in title.lower() or name.split()[0].lower() in title.lower()):
                items.append({"title": title, "url": link, "published": pub})
                if len(items) >= max_items:
                    break
    except Exception:
        pass
    return items


def load_monitored_positions(
    watchlist_path: Path = DEFAULT_WATCHLIST_PATH,
    portfolio_path: Path | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Collect positions with an explicit thesis from watchlist.json and active SQLite `paper_portfolio`."""
    import db as komitet_db

    by_ticker: dict[str, dict[str, Any]] = {}

    # 1. Watchlist entries that define a thesis or held=true (human-editable config!)
    if watchlist_path.exists():
        wl = json.loads(watchlist_path.read_text(encoding="utf-8"))
        for market_key, m_label in (("gpw", "GPW"), ("usa", "USA")):
            for item in wl.get(market_key, []):
                thesis = (item.get("thesis") or "").strip()
                held = bool(item.get("held", False))
                if not thesis and not held:
                    continue
                t = item["ticker"].upper()
                by_ticker[t] = {
                    "ticker": t,
                    "name": item.get("name") or t,
                    "market": m_label,
                    "source": "watchlist",
                    "thesis": thesis or "(Brak wpisanej tezy — uzupełnij przez --set-thesis)",
                    "invalidation_triggers": item.get("invalidation_triggers") or [],
                    "entry_price": item.get("entry_price"),
                    "entry_date": item.get("entry_date"),
                }

    # 2. Active positions in SQLite `paper_portfolio` (or optional JSON override in unit tests)
    pf: list[dict[str, Any]] = []
    if portfolio_path is not None and str(portfolio_path).endswith(".json") and portfolio_path.exists():
        raw_pf = json.loads(portfolio_path.read_text(encoding="utf-8"))
        if isinstance(raw_pf, list):
            pf = raw_pf
    else:
        pf = komitet_db.list_portfolio_positions(include_closed=False, db_path=db_path)

    for pos in pf:
        if pos.get("status") == "closed":
            continue
        t = str(pos["ticker"]).upper()
        m_label = "GPW" if str(pos.get("rynek", "")).upper() == "GPW" or t.endswith(".WA") else "USA"
        if t in by_ticker:
            by_ticker[t]["source"] = "watchlist+paper_portfolio"
            if not by_ticker[t].get("entry_price"):
                by_ticker[t]["entry_price"] = pos.get("cena_wejscia")
                by_ticker[t]["entry_date"] = pos.get("data_wejscia")
        else:
            by_ticker[t] = {
                "ticker": t,
                "name": t,
                "market": m_label,
                "source": "paper_portfolio",
                "thesis": pos.get("teza_skrot") or "",
                "invalidation_triggers": [pos["glowne_ryzyko"]] if pos.get("glowne_ryzyko") else [],
                "entry_price": pos.get("cena_wejscia"),
                "entry_date": pos.get("data_wejscia"),
            }

    return list(by_ticker.values())


def evaluate_monitored_position(
    pos: dict[str, Any],
    today: date | None = None,
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run quantitative thesis-health checks and collect recent filings/news for one stock."""
    import data_provider

    ref_day = today or datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    ticker = pos["ticker"]
    tk = yf.Ticker(ticker)
    info = data_provider.get_fundamentals(ticker, use_cache=use_cache, db_path=db_path)

    name = pos.get("name")
    if not name or name == ticker:
        name = info.get("shortName") or info.get("longName") or ticker

    latest_p = data_provider.get_latest_price(ticker, use_cache=use_cache, db_path=db_path)
    price_raw = (latest_p or {}).get("price") or info.get("regularMarketPrice") or info.get("currentPrice")
    curr_price = round(float(price_raw), 2) if price_raw is not None else None
    entry_price = _safe_float(pos.get("entry_price"))
    pnl_pct = (
        round(((curr_price - entry_price) / entry_price) * 100.0, 2)
        if curr_price is not None and entry_price and entry_price > 0
        else None
    )

    try:
        q_inc = tk.quarterly_income_stmt
    except Exception:
        q_inc = None
    try:
        q_bs = tk.quarterly_balance_sheet
    except Exception:
        q_bs = None
    try:
        divs = tk.dividends
    except Exception:
        divs = None

    margin_chk = check_quarterly_margin_erosion(q_inc)
    debt_chk = check_debt_spike(q_bs, info)
    div_chk = check_dividend_cut(divs)
    eg_info = earnings_guard.evaluate_earnings_guard(tk, info=info, today=ref_day)

    fresh_earnings_14d = False
    last_ed_str = eg_info.get("last_earnings_date")
    if last_ed_str:
        try:
            days_since = (ref_day - datetime.strptime(last_ed_str, "%Y-%m-%d").date()).days
            fresh_earnings_14d = 0 <= days_since <= 14
        except ValueError:
            pass

    recent_news = fetch_recent_material_news(ticker, name, pos["market"])

    red_flags: list[str] = []
    if margin_chk["gross_margin_decline_3q"]:
        red_flags.append(f"spadek marży brutto 3 kwartały z rzędu ({margin_chk['gross_margins_4q_pct']})")
    if margin_chk["operating_margin_decline_3q"]:
        red_flags.append(f"spadek marży operacyjnej 3 kwartały z rzędu ({margin_chk['operating_margins_4q_pct']})")
    if debt_chk["triggered"]:
        red_flags.extend(debt_chk["flags"])
    if div_chk["dividend_cut_detected"]:
        red_flags.append(
            f"cięcie dywidendy o {div_chk['change_pct']}% ({div_chk['reference_prior_dividend']} -> {div_chk['latest_dividend']})"
        )

    if red_flags:
        status = "BROKEN_THESIS_CANDIDATE"
    elif fresh_earnings_14d:
        status = "CHECK_NEW_REPORT"
    else:
        status = "INTACT"

    return {
        "ticker": ticker,
        "name": name,
        "market": pos["market"],
        "source": pos["source"],
        "thesis": pos["thesis"],
        "invalidation_triggers": pos["invalidation_triggers"],
        "entry_date": pos.get("entry_date"),
        "entry_price": entry_price,
        "current_price": curr_price,
        "pnl_since_entry_pct": pnl_pct,
        "status": status,
        "red_flags": red_flags,
        "fresh_earnings_within_14d": fresh_earnings_14d,
        "last_earnings_date": last_ed_str,
        "next_earnings_date": eg_info.get("next_earnings_date"),
        "margin_check": margin_chk,
        "debt_check": debt_chk,
        "dividend_check": div_chk,
        "recent_news_14d": recent_news,
    }


def set_watchlist_thesis(
    ticker: str,
    thesis: str,
    triggers: list[str] | None = None,
    held: bool = True,
    watchlist_path: Path = DEFAULT_WATCHLIST_PATH,
) -> bool:
    """Attach or update a thesis & invalidation triggers on an existing watchlist ticker."""
    if not watchlist_path.exists():
        return False
    wl = json.loads(watchlist_path.read_text(encoding="utf-8"))
    t_up = ticker.strip().upper()
    updated = False
    for section in ("gpw", "usa"):
        for item in wl.get(section, []):
            if str(item.get("ticker", "")).upper() == t_up:
                item["held"] = held
                item["thesis"] = thesis.strip()
                if triggers is not None:
                    item["invalidation_triggers"] = [x.strip() for x in triggers if x.strip()]
                updated = True
                break
    if updated:
        watchlist_path.write_text(json.dumps(wl, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return updated


def run_monitor(
    watchlist_path: Path = DEFAULT_WATCHLIST_PATH,
    portfolio_path: Path | None = None,
    output_path: Path | None = None,
    db_path: Path | str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    import db as komitet_db

    now_utc = datetime.now(timezone.utc)
    now_pl = now_utc.astimezone(WARSAW_TZ)
    today_iso = now_pl.strftime("%Y-%m-%d")

    positions = load_monitored_positions(watchlist_path=watchlist_path, portfolio_path=portfolio_path, db_path=db_path)
    logger.info("Strażnik Tezy: monitoruję %d pozycji (watchlist z tezą + aktywny SQLite paper_portfolio)...", len(positions))

    results: list[dict[str, Any]] = []
    for pos in positions:
        results.append(evaluate_monitored_position(pos, today=now_pl.date(), use_cache=use_cache, db_path=db_path))

    broken_count = sum(1 for r in results if r["status"] == "BROKEN_THESIS_CANDIDATE")
    new_rep_count = sum(1 for r in results if r["status"] == "CHECK_NEW_REPORT")

    payload = {
        "generated_at_utc": now_utc.isoformat(),
        "generated_at_warsaw": now_pl.strftime("%Y-%m-%d %H:%M %Z"),
        "monitored_count": len(results),
        "broken_thesis_candidates": broken_count,
        "fresh_earnings_checks": new_rep_count,
        "positions": results,
    }

    komitet_db.save_thesis_reviews(results, review_date=today_iso, db_path=db_path)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info(
        "[OK] Zapisano przeglądy do SQLite (`thesis_reviews`) | Monitorowane: %d | Alarmy złamanej tezy: %d | Świeże raporty (14d): %d | PROCESSED_COUNT=%d",
        len(results),
        broken_count,
        new_rep_count,
        len(results),
    )
    for r in results:
        logger.info("  * %-8s | %-23s | Red flags: %s", r["ticker"], r["status"], r["red_flags"] or "brak")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Sell-Side Monitor (Strażnik Tezy -> SQLite).")
    parser.add_argument("--set-thesis", metavar="TICKER", help="Save a 1-2 sentence thesis on a watchlist.json ticker.")
    parser.add_argument("--thesis", help="Thesis text (used with --set-thesis).")
    parser.add_argument("--triggers", help="Semicolon-separated invalidation triggers (used with --set-thesis).")
    parser.add_argument("--watchlist", type=Path, default=DEFAULT_WATCHLIST_PATH)
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db.")
    parser.add_argument("--no-cache", action="store_true", help="Bypass daily SQLite price_cache.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON export path.")
    args = parser.parse_args()

    if args.set_thesis:
        if not args.thesis:
            parser.error("Opcja --set-thesis wymaga podania --thesis.")
        trig_list = args.triggers.split(";") if args.triggers else None
        ok = set_watchlist_thesis(args.set_thesis, args.thesis, triggers=trig_list, watchlist_path=args.watchlist)
        if ok:
            print(f"[OK] Zapisano tezę dla {args.set_thesis.upper()} w {args.watchlist}.")
        else:
            print(f"[BŁĄD] Nie znaleziono tickera {args.set_thesis.upper()} w {args.watchlist}.", file=sys.stderr)
            sys.exit(1)
        return

    run_monitor(
        watchlist_path=args.watchlist,
        output_path=args.output,
        db_path=args.db,
        use_cache=not args.no_cache,
    )


if __name__ == "__main__":
    main()
