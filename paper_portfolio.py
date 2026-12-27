#!/usr/bin/env python3
"""Virtual paper-trading portfolio and 30/90/180-day Alpha evaluator (SQLite + data_provider).

Modes:
  1. Add a passing committee pick (>= 7.5/10):
     python paper_portfolio.py --add <ticker> <market> <type> <score> <thesis> <risk>

  2. Evaluate active positions against 30d / 90d / 180d milestones & benchmark Alpha:
     python paper_portfolio.py --evaluate [--as-of YYYY-MM-DD] [--no-cache]

  3. Mark a position's milestone as audited (called by Agent-Audytor):
     python paper_portfolio.py --mark-audited <id> <30d|90d|180d>

Benchmarks:
  - GPW            -> WIG.WA (Stooq `wig` first, fallback `ETFBW20TR.WA` / yfinance)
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

import data_provider
import db

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

DUPLICATE_WINDOW_DAYS = 14
MILESTONES: tuple[tuple[int, str, str, str], ...] = (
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


def _is_json_file(path: Path | None) -> bool:
    return path is not None and str(path).endswith(".json")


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
    m_up = market.strip().upper()
    if m_up == "GPW" or ticker.upper().endswith(".WA"):
        return ["WIG.WA", "ETFBW20TR.WA"]
    return ["^GSPC"]


def fetch_current_price(
    symbol: str,
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> tuple[float | None, str | None]:
    """Fetch latest market price and currency via data_provider (Stooq GPW -> yfinance + cache)."""
    res = data_provider.get_latest_price(symbol, use_cache=use_cache, db_path=db_path)
    if res and res.get("price") is not None and float(res["price"]) > 0:
        return round(float(res["price"]), 4), res.get("currency")
    return None, None


def fetch_benchmark_price(
    market: str,
    ticker: str = "",
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> tuple[str | None, float | None]:
    for bench in resolve_benchmark_candidates(market, ticker):
        price, _ = fetch_current_price(bench, use_cache=use_cache, db_path=db_path)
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


def _load_portfolio(portfolio_path: Path | None = None, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    if _is_json_file(portfolio_path):
        assert portfolio_path is not None
        return load_json_list(portfolio_path)
    return db.list_portfolio_positions(include_closed=True, db_path=db_path)


def add_position(
    ticker: str,
    market: str,
    typ: str,
    score: float,
    thesis: str,
    risk: str,
    entry_date_str: str | None = None,
    portfolio_path: Path | None = None,
    db_path: Path | str | None = None,
    use_cache: bool = True,
) -> tuple[str, dict[str, Any] | None]:
    """Add a new paper-portfolio entry if no duplicate exists in the last 14 days."""
    ticker_clean = ticker.strip().upper()
    market_clean = market.strip().upper()
    today_pl = datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    entry_dt = _parse_iso_date(entry_date_str) if entry_date_str else today_pl
    entry_iso = entry_dt.strftime("%Y-%m-%d")

    portfolio = _load_portfolio(portfolio_path=portfolio_path, db_path=db_path)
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

    stock_price, currency = fetch_current_price(ticker_clean, use_cache=use_cache, db_path=db_path)
    if stock_price is None:
        logger.error("Nie udało się pobrać ceny spółki %s.", ticker_clean)
        return "error", None

    bench_ticker, bench_price = fetch_benchmark_price(market_clean, ticker_clean, use_cache=use_cache, db_path=db_path)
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
        "waluta": currency or ("PLN" if market_clean == "GPW" or ticker_clean.endswith(".WA") else "USD"),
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

    if _is_json_file(portfolio_path):
        assert portfolio_path is not None
        portfolio.append(entry)
        save_json_list(portfolio, portfolio_path)
    else:
        db.upsert_portfolio_position(entry, db_path=db_path)

    logger.info(
        "[OK] Dodano pozycję %s: %s (%s | %s | %.1f/10) @ %.2f %s vs %s @ %.2f | PROCESSED_COUNT=1",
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
    portfolio_path: Path | None = None,
    audit_due_path: Path | None = None,
    db_path: Path | str | None = None,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Evaluate all non-closed positions, update SQLite `paper_portfolio`, and return due items."""
    today_pl = datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    as_of_dt = _parse_iso_date(as_of_str) if as_of_str else today_pl
    as_of_iso = as_of_dt.strftime("%Y-%m-%d")

    portfolio = _load_portfolio(portfolio_path=portfolio_path, db_path=db_path)
    audit_due: list[dict[str, Any]] = []
    bench_cache: dict[str, float | None] = {}
    updated_positions: list[dict[str, Any]] = []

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

        curr_price, _ = fetch_current_price(ticker, use_cache=use_cache, db_path=db_path)
        if bench_ticker not in bench_cache:
            b_price, _ = fetch_current_price(bench_ticker, use_cache=use_cache, db_path=db_path)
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
        updated_positions.append(pos)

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

    if _is_json_file(portfolio_path):
        assert portfolio_path is not None
        if updated_positions:
            save_json_list(portfolio, portfolio_path)
    else:
        for pos in updated_positions:
            db.upsert_portfolio_position(pos, db_path=db_path)

    if _is_json_file(audit_due_path):
        assert audit_due_path is not None
        save_json_list(audit_due, audit_due_path)

    logger.info(
        "[OK] Ewaluacja na dzień %s zakończona: %d pozycji w portfelu, %d gotowych do audytu | PROCESSED_COUNT=%d",
        as_of_iso,
        len(portfolio),
        len(audit_due),
        len(portfolio),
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
    portfolio_path: Path | None = None,
    audit_due_path: Path | None = None,
    db_path: Path | str | None = None,
) -> bool:
    milestone_map = {"30d": "audited_30d", "90d": "audited_90d", "180d": "closed"}
    if milestone not in milestone_map:
        logger.error("Nieprawidłowy próg '%s'. Dozwolone: 30d, 90d, 180d.", milestone)
        return False

    target_status = milestone_map[milestone]
    if _is_json_file(portfolio_path):
        assert portfolio_path is not None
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
        if _is_json_file(audit_due_path) and audit_due_path is not None and audit_due_path.exists():
            due_items = load_json_list(audit_due_path)
            remaining = [d for d in due_items if not (str(d.get("id")) == entry_id and str(d.get("milestone")) == milestone)]
            if len(remaining) != len(due_items):
                save_json_list(remaining, audit_due_path)
    else:
        pos = db.get_portfolio_position(entry_id, db_path=db_path)
        if not pos:
            logger.error("Nie znaleziono pozycji o id '%s' w SQLite (`paper_portfolio`).", entry_id)
            return False
        pos["status"] = target_status
        db.upsert_portfolio_position(pos, db_path=db_path)

    logger.info("[OK] Oznaczono pozycję %s jako '%s'.", entry_id, target_status)
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Virtual paper portfolio manager & Alpha evaluator (SQLite + data_provider)."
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
        help="Evaluate active positions against 30d/90d/180d milestones and print due JSON.",
    )
    parser.add_argument(
        "--mark-audited",
        nargs=2,
        metavar=("ID", "MILESTONE"),
        help="Advance position status after audit (MILESTONE: 30d, 90d, or 180d).",
    )
    parser.add_argument("--date", help="Override entry date (YYYY-MM-DD) for --add.")
    parser.add_argument("--as-of", help="Override evaluation date (YYYY-MM-DD) for --evaluate.")
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db.")
    parser.add_argument("--no-cache", action="store_true", help="Bypass daily price_cache.")
    parser.add_argument("--json", action="store_true", help="Print --evaluate due items as JSON.")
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
            db_path=args.db,
            use_cache=not args.no_cache,
        )
        if status == "error":
            sys.exit(1)

    elif args.evaluate:
        due = evaluate_portfolio(
            as_of_str=args.as_of,
            db_path=args.db,
            use_cache=not args.no_cache,
        )
        if args.json:
            print(json.dumps(due, ensure_ascii=False, indent=2))

    elif args.mark_audited:
        entry_id, milestone = args.mark_audited
        ok = mark_audited(entry_id=entry_id, milestone=milestone, db_path=args.db)
        if not ok:
            sys.exit(1)


if __name__ == "__main__":
    main()
