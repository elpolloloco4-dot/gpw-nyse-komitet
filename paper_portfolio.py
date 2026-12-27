#!/usr/bin/env python3
"""Virtual paper-trading portfolio and 30/90/180-day Alpha evaluator.

Modes:
  1. Add a passing committee pick (>= 7.5/10):
     python paper_portfolio.py --add <ticker> <market> <type> <score> <thesis> <risk>

  2. Evaluate active positions against 30d / 90d / 180d milestones & benchmark Alpha:
     python paper_portfolio.py --evaluate [--as-of YYYY-MM-DD]

  3. Mark a position's milestone as audited (called by Agent-Audytor):
     python paper_portfolio.py --mark-audited <id> <30d|90d|180d>

Benchmarks (verified live in yfinance):
  - GPW            -> WIG.WA (fallback: ETFBW20TR.WA)
  - NYSE / NASDAQ  -> ^GSPC (S&P 500)
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_PORTFOLIO_PATH = ROOT_DIR / "data" / "paper_portfolio.json"
DEFAULT_AUDIT_DUE_PATH = ROOT_DIR / "data" / "audit_due.json"

DUPLICATE_WINDOW_DAYS = 14
MILESTONES: tuple[tuple[int, str, str, str], ...] = (
    # (min_days, milestone_key, return_field, next_status)
    (30, "30d", "return_30d", "audited_30d"),
    (90, "90d", "return_90d", "audited_90d"),
    (180, "180d", "return_180d", "closed"),
)
STATUS_ORDER = {
    "active": 0,
    "audited_30d": 1,
    "audited_90d": 2,
    "closed": 3,
}
UNDERPERFORM_ALPHA_THRESHOLD_PP = -5.0
UNDERPERFORM_RETURN_THRESHOLD_PCT = -10.0

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("paper_portfolio")


def load_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_json_list(items: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def resolve_benchmark_candidates(market: str, ticker: str = "") -> list[str]:
    """Return ordered list of benchmark tickers (primary + fallback) for a market."""
    m_up = market.strip().upper()
    if m_up == "GPW" or ticker.upper().endswith(".WA"):
        return ["WIG.WA", "ETFBW20TR.WA"]
    return ["^GSPC"]


def fetch_current_price(symbol: str, retries: int = 3) -> tuple[float | None, str | None]:
    """Fetch latest market price and currency for a stock or index via yfinance with retry."""
    import time

    for attempt in range(1, retries + 1):
        try:
            tk = yf.Ticker(symbol)
            info = tk.info or {}
            currency = info.get("currency")
            price_raw = info.get("regularMarketPrice") or info.get("currentPrice")
            if price_raw is not None:
                price = float(price_raw)
                if price > 0:
                    return round(price, 4), currency

            hist = tk.history(period="10d", auto_adjust=False)
            if hist is not None and not hist.empty and "Close" in hist.columns:
                closes = hist["Close"].dropna()
                if not closes.empty:
                    price = float(closes.iloc[-1])
                    if price > 0:
                        return round(price, 4), currency
        except Exception as exc:
            logger.debug("Price fetch attempt %d failed for %s: %s", attempt, symbol, exc)

        if attempt < retries:
            time.sleep(1.5)
    return None, None


def fetch_benchmark_price(market: str, ticker: str = "") -> tuple[str | None, float | None]:
    """Fetch benchmark ticker and latest price with automatic GPW fallback."""
    for bench in resolve_benchmark_candidates(market, ticker):
        price, _ = fetch_current_price(bench)
        if price is not None:
            return bench, price
    return None, None


def _parse_iso_date(date_str: str) -> date:
    return datetime.strptime(date_str[:10], "%Y-%m-%d").date()


def has_recent_duplicate(
    portfolio: list[dict[str, Any]],
    ticker: str,
    entry_date: date,
    window_days: int = DUPLICATE_WINDOW_DAYS,
) -> dict[str, Any] | None:
    """Return existing entry if same ticker was already added within `window_days`."""
    t_up = ticker.upper()
    for item in portfolio:
        if str(item.get("ticker", "")).upper() != t_up:
            continue
        raw_dt = item.get("data_wejscia")
        if not raw_dt:
            continue
        try:
            existing_dt = _parse_iso_date(str(raw_dt))
            if abs((entry_date - existing_dt).days) < window_days:
                return item
        except ValueError:
            continue
    return None


def add_position(
    ticker: str,
    market: str,
    typ: str,
    score: float,
    thesis: str,
    risk: str,
    entry_date_str: str | None = None,
    portfolio_path: Path = DEFAULT_PORTFOLIO_PATH,
) -> tuple[str, dict[str, Any] | None]:
    """Add a new paper-portfolio entry if no duplicate exists in the last 14 days.

    Returns (status_code, entry_or_existing) where status_code is 'added', 'duplicate', or 'error'.
    """
    ticker_clean = ticker.strip().upper()
    market_clean = market.strip().upper()
    today_pl = datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    entry_dt = _parse_iso_date(entry_date_str) if entry_date_str else today_pl
    entry_iso = entry_dt.strftime("%Y-%m-%d")

    portfolio = load_json_list(portfolio_path)
    dup = has_recent_duplicate(portfolio, ticker_clean, entry_dt, window_days=DUPLICATE_WINDOW_DAYS)
    if dup is not None:
        logger.info(
            "[SKIP] Duplikat %s w oknie %d dni (istniejący wpis: %s z %s).",
            ticker_clean,
            DUPLICATE_WINDOW_DAYS,
            dup.get("id"),
            dup.get("data_wejscia"),
        )
        return "duplicate", dup

    stock_price, currency = fetch_current_price(ticker_clean)
    if stock_price is None:
        logger.error("Nie udało się pobrać ceny spółki %s z yfinance.", ticker_clean)
        return "error", None

    bench_ticker, bench_price = fetch_benchmark_price(market_clean, ticker_clean)
    if bench_ticker is None or bench_price is None:
        logger.error("Nie udało się pobrać ceny benchmarku dla rynku %s.", market_clean)
        return "error", None

    base_id = f"{entry_iso}_{ticker_clean}"
    existing_ids = {str(p.get("id")) for p in portfolio}
    entry_id = base_id
    suffix = 2
    while entry_id in existing_ids:
        entry_id = f"{base_id}_{suffix}"
        suffix += 1

    entry: dict[str, Any] = {
        "id": entry_id,
        "ticker": ticker_clean,
        "rynek": market_clean,
        "typ": typ.strip(),
        "waluta": currency or ("PLN" if market_clean == "GPW" else "USD"),
        "data_wejscia": entry_iso,
        "cena_wejscia": round(stock_price, 2),
        "ocena_komitetu": round(float(score), 2),
        "teza_skrot": thesis.strip(),
        "glowne_ryzyko": risk.strip(),
        "benchmark_ticker": bench_ticker,
        "benchmark_cena_wejscia": round(bench_price, 2),
        "return_30d": None,
        "return_90d": None,
        "return_180d": None,
        "alpha_vs_benchmark": None,
        "milestones": {},
        "status": "active",
    }

    portfolio.append(entry)
    save_json_list(portfolio, portfolio_path)
    logger.info(
        "[OK] Dodano pozycję %s: %s (%s | %s | %.1f/10) @ %.2f %s vs %s @ %.2f",
        entry_id,
        ticker_clean,
        market_clean,
        entry["typ"],
        entry["ocena_komitetu"],
        entry["cena_wejscia"],
        entry["waluta"],
        bench_ticker,
        entry["benchmark_cena_wejscia"],
    )
    return "added", entry


def determine_due_milestone(status: str, days_elapsed: int) -> tuple[str, str, str] | None:
    """Return highest due milestone (milestone_key, return_field, next_status) not yet audited."""
    curr_rank = STATUS_ORDER.get(status, 0)
    if curr_rank >= STATUS_ORDER["closed"]:
        return None

    due: tuple[str, str, str] | None = None
    for min_days, m_key, ret_field, next_status in MILESTONES:
        target_rank = STATUS_ORDER[next_status]
        if days_elapsed >= min_days and curr_rank < target_rank:
            due = (m_key, ret_field, next_status)
    return due


def evaluate_portfolio(
    as_of_str: str | None = None,
    portfolio_path: Path = DEFAULT_PORTFOLIO_PATH,
    audit_due_path: Path = DEFAULT_AUDIT_DUE_PATH,
) -> list[dict[str, Any]]:
    """Evaluate all non-closed positions, update return/alpha fields, and write data/audit_due.json."""
    today_pl = datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    as_of_dt = _parse_iso_date(as_of_str) if as_of_str else today_pl
    as_of_iso = as_of_dt.strftime("%Y-%m-%d")

    portfolio = load_json_list(portfolio_path)
    audit_due: list[dict[str, Any]] = []
    bench_cache: dict[str, float | None] = {}
    updated = False

    for pos in portfolio:
        status = str(pos.get("status", "active"))
        if status == "closed":
            continue

        entry_dt = _parse_iso_date(str(pos["data_wejscia"]))
        days_elapsed = (as_of_dt - entry_dt).days
        due = determine_due_milestone(status, days_elapsed)
        if due is None:
            continue

        m_key, ret_field, next_status = due
        ticker = str(pos["ticker"])
        bench_ticker = str(pos.get("benchmark_ticker") or resolve_benchmark_candidates(pos.get("rynek", ""), ticker)[0])

        curr_price, _ = fetch_current_price(ticker)
        if bench_ticker not in bench_cache:
            b_price, _ = fetch_current_price(bench_ticker)
            bench_cache[bench_ticker] = b_price
        curr_bench = bench_cache[bench_ticker]

        entry_price = float(pos["cena_wejscia"])
        entry_bench = float(pos["benchmark_cena_wejscia"])
        if curr_price is None or curr_bench is None or entry_price <= 0 or entry_bench <= 0:
            logger.warning("Pominięto rozliczenie %s (%s) — brak aktualnej ceny spółki lub benchmarku.", pos.get("id"), ticker)
            continue

        stock_ret = round(((curr_price - entry_price) / entry_price) * 100.0, 2)
        bench_ret = round(((curr_bench - entry_bench) / entry_bench) * 100.0, 2)
        alpha_pp = round(stock_ret - bench_ret, 2)

        pos[ret_field] = stock_ret
        pos["alpha_vs_benchmark"] = alpha_pp
        pos.setdefault("milestones", {})[m_key] = {
            "evaluated_at": as_of_iso,
            "days_elapsed": days_elapsed,
            "current_price": round(curr_price, 2),
            "stock_return_pct": stock_ret,
            "benchmark_price": round(curr_bench, 2),
            "benchmark_return_pct": bench_ret,
            "alpha_pp": alpha_pp,
        }
        updated = True

        requires_post_mortem = (
            alpha_pp < UNDERPERFORM_ALPHA_THRESHOLD_PP
            or stock_ret < UNDERPERFORM_RETURN_THRESHOLD_PCT
        )
        outperformer = alpha_pp > 5.0

        audit_due.append(
            {
                "id": pos["id"],
                "ticker": ticker,
                "rynek": pos.get("rynek"),
                "typ": pos.get("typ"),
                "waluta": pos.get("waluta"),
                "data_wejscia": pos["data_wejscia"],
                "evaluated_at": as_of_iso,
                "days_elapsed": days_elapsed,
                "milestone": m_key,
                "next_status": next_status,
                "ocena_komitetu": pos.get("ocena_komitetu"),
                "cena_wejscia": entry_price,
                "cena_aktualna": round(curr_price, 2),
                "stock_return_pct": stock_ret,
                "benchmark_ticker": bench_ticker,
                "benchmark_return_pct": bench_ret,
                "alpha_vs_benchmark": alpha_pp,
                "requires_post_mortem": requires_post_mortem,
                "strong_outperformer": outperformer,
                "teza_skrot": pos.get("teza_skrot"),
                "glowne_ryzyko": pos.get("glowne_ryzyko"),
                "original_report_path": f"raporty/{pos['data_wejscia']}.md",
            }
        )

    if updated:
        save_json_list(portfolio, portfolio_path)
    save_json_list(audit_due, audit_due_path)

    logger.info(
        "[OK] Ewaluacja na dzień %s zakończona: %d pozycji w portfelu, %d gotowych do audytu (zapisano w %s).",
        as_of_iso,
        len(portfolio),
        len(audit_due),
        audit_due_path,
    )
    for item in audit_due:
        flag = " [POST-MORTEM]" if item["requires_post_mortem"] else (" [OUTPERFORMER]" if item["strong_outperformer"] else "")
        logger.info(
            "  * %-14s | %-4s | Zwrot: %+.2f%% vs %s %+.2f%% | Alpha: %+.2f p.p.%s",
            item["id"],
            item["milestone"],
            item["stock_return_pct"],
            item["benchmark_ticker"],
            item["benchmark_return_pct"],
            item["alpha_vs_benchmark"],
            flag,
        )
    return audit_due


def mark_audited(
    entry_id: str,
    milestone: str,
    portfolio_path: Path = DEFAULT_PORTFOLIO_PATH,
    audit_due_path: Path = DEFAULT_AUDIT_DUE_PATH,
) -> bool:
    """Advance position status after Agent-Audytor completes an audit milestone."""
    milestone_map = {"30d": "audited_30d", "90d": "audited_90d", "180d": "closed"}
    if milestone not in milestone_map:
        logger.error("Nieprawidłowy próg '%s'. Dozwolone: 30d, 90d, 180d.", milestone)
        return False

    target_status = milestone_map[milestone]
    portfolio = load_json_list(portfolio_path)
    found = False
    for pos in portfolio:
        if str(pos.get("id")) == entry_id:
            pos["status"] = target_status
            found = True
            break

    if not found:
        logger.error("Nie znaleziono pozycji o id '%s' w %s.", entry_id, portfolio_path)
        return False

    save_json_list(portfolio, portfolio_path)

    # Remove audited item from data/audit_due.json if present
    if audit_due_path.exists():
        due_items = load_json_list(audit_due_path)
        remaining = [d for d in due_items if not (str(d.get("id")) == entry_id and str(d.get("milestone")) == milestone)]
        if len(remaining) != len(due_items):
            save_json_list(remaining, audit_due_path)

    logger.info("[OK] Oznaczono pozycję %s jako '%s'.", entry_id, target_status)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Virtual paper portfolio manager & Alpha evaluator (GPW + NYSE/Nasdaq)."
    )
    parser.add_argument(
        "--add",
        nargs=6,
        metavar=("TICKER", "MARKET", "TYPE", "SCORE", "THESIS", "RISK"),
        help="Add a passing committee pick (>=7.5/10) with live stock & benchmark prices.",
    )
    parser.add_argument(
        "--evaluate",
        action="store_true",
        help="Evaluate active positions against 30d/90d/180d milestones and write data/audit_due.json.",
    )
    parser.add_argument(
        "--mark-audited",
        nargs=2,
        metavar=("ID", "MILESTONE"),
        help="Advance position status after audit (MILESTONE: 30d, 90d, or 180d).",
    )
    parser.add_argument("--date", help="Override entry date (YYYY-MM-DD) for --add.")
    parser.add_argument("--as-of", help="Override evaluation date (YYYY-MM-DD) for --evaluate.")
    parser.add_argument("--file", type=Path, default=DEFAULT_PORTFOLIO_PATH, help="Path to paper_portfolio.json")
    parser.add_argument("--audit-file", type=Path, default=DEFAULT_AUDIT_DUE_PATH, help="Path to audit_due.json")
    args = parser.parse_args()

    modes_selected = sum([bool(args.add), bool(args.evaluate), bool(args.mark_audited)])
    if modes_selected != 1:
        parser.error("Wybierz dokładnie jeden tryb: --add, --evaluate albo --mark-audited.")

    if args.add:
        ticker, market, typ, score_str, thesis, risk = args.add
        try:
            score_val = float(score_str.replace(",", "."))
        except ValueError:
            print(f"[BŁĄD] Nieprawidłowa ocena: {score_str}", file=sys.stderr)
            sys.exit(1)
        status, _ = add_position(
            ticker=ticker,
            market=market,
            typ=typ,
            score=score_val,
            thesis=thesis,
            risk=risk,
            entry_date_str=args.date,
            portfolio_path=args.file,
        )
        if status == "error":
            sys.exit(1)

    elif args.evaluate:
        evaluate_portfolio(
            as_of_str=args.as_of,
            portfolio_path=args.file,
            audit_due_path=args.audit_file,
        )

    elif args.mark_audited:
        entry_id, milestone = args.mark_audited
        ok = mark_audited(
            entry_id=entry_id,
            milestone=milestone,
            portfolio_path=args.file,
            audit_due_path=args.audit_file,
        )
        if not ok:
            sys.exit(1)


if __name__ == "__main__":
    main()
