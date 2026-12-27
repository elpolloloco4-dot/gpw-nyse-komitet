#!/usr/bin/env python3
"""Earnings Guard (Tarcza przed wynikami) and post-earnings re-evaluation queue.

Prevents buying a stock right before quarterly earnings (< 5 business days):
- Resolves upcoming earnings date via yfinance (`tk.calendar` / `earningsTimestampStart`).
- Counts business days (Mon-Fri) until earnings.
- If `0 <= business_days < 5`, triggers Earnings Guard so Agent-Decydent sets status
  to "Wstrzymane przed wynikami" and defers the ticker to `data/post_earnings_queue.json`
  for automatic re-evaluation on the next business day after earnings.

CLI usage:
    python earnings_guard.py --check NVDA
    python earnings_guard.py --defer NVDA NASDAQ Growth 2027-02-24 "Raport za 3 dni robocze"
    python earnings_guard.py --due [--as-of YYYY-MM-DD]
    python earnings_guard.py --resolve NVDA [--verdict "PRZECHODZI (8.1/10)"]
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yfinance as yf

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_QUEUE_PATH = ROOT_DIR / "data" / "post_earnings_queue.json"
DEFAULT_GUARD_BUSINESS_DAYS = 5

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("earnings_guard")


def load_queue(path: Path = DEFAULT_QUEUE_PATH) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_queue(items: list[dict[str, Any]], path: Path = DEFAULT_QUEUE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")


def _parse_iso_date(value: str) -> date:
    return datetime.strptime(value[:10], "%Y-%m-%d").date()


def count_business_days(start: date, end: date) -> int:
    """Count weekday steps (Mon-Fri) from `start` to `end` (0 if same day, negative if past)."""
    if end == start:
        return 0
    step = 1 if end > start else -1
    cur = start
    days = 0
    while cur != end:
        cur += timedelta(days=step)
        if cur.weekday() < 5:
            days += step
    return days


def next_business_day(d: date) -> date:
    """Return the first weekday (Mon-Fri) strictly after `d`."""
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


def _coerce_date(val: Any) -> date | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    if hasattr(val, "to_pydatetime"):
        try:
            return val.to_pydatetime().date()
        except Exception:
            return None
    if isinstance(val, (int, float)) and val > 1_000_000_000:
        try:
            return datetime.fromtimestamp(float(val), tz=timezone.utc).date()
        except Exception:
            return None
    if isinstance(val, str):
        try:
            return _parse_iso_date(val)
        except ValueError:
            return None
    return None


def extract_earnings_dates(
    tk: yf.Ticker | None,
    info: dict[str, Any] | None = None,
    calendar_override: Any = None,
) -> tuple[list[date], date | None]:
    """Return (candidate_upcoming_dates, last_known_past_date) from yfinance calendar & info."""
    candidates: list[date] = []
    last_past: date | None = None

    cal = calendar_override
    if cal is None and tk is not None:
        try:
            cal = tk.calendar
        except Exception:
            cal = None

    if isinstance(cal, dict):
        raw_ed = cal.get("Earnings Date")
        if isinstance(raw_ed, list):
            for item in raw_ed:
                d = _coerce_date(item)
                if d is not None:
                    candidates.append(d)
        else:
            d = _coerce_date(raw_ed)
            if d is not None:
                candidates.append(d)

    info_dict = info or {}
    for key in ("earningsTimestampStart", "earningsTimestampEnd"):
        d = _coerce_date(info_dict.get(key))
        if d is not None:
            candidates.append(d)

    last_ts = _coerce_date(info_dict.get("earningsTimestamp"))
    if last_ts is not None:
        last_past = last_ts

    unique_sorted = sorted(set(candidates))
    return unique_sorted, last_past


def evaluate_earnings_guard(
    tk: yf.Ticker | None,
    info: dict[str, Any] | None = None,
    today: date | None = None,
    guard_business_days: int = DEFAULT_GUARD_BUSINESS_DAYS,
    calendar_override: Any = None,
) -> dict[str, Any]:
    """Check if upcoming earnings fall within `< guard_business_days` business days."""
    ref_day = today or datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    candidates, last_ts = extract_earnings_dates(tk, info=info, calendar_override=calendar_override)

    upcoming = [d for d in candidates if d >= ref_day]
    past_dates = [d for d in candidates if d < ref_day]
    if last_ts is not None and last_ts < ref_day:
        past_dates.append(last_ts)
    last_earnings = max(past_dates) if past_dates else None

    if not upcoming:
        return {
            "next_earnings_date": None,
            "last_earnings_date": last_earnings.strftime("%Y-%m-%d") if last_earnings else None,
            "business_days_until_earnings": None,
            "guard_triggered": False,
            "recheck_after_date": None,
            "status": "NO_DATE_AVAILABLE",
            "reason": "Brak potwierdzonej przyszłej daty raportu w yfinance.",
        }

    next_ed = upcoming[0]
    bdays = count_business_days(ref_day, next_ed)
    triggered = 0 <= bdays < guard_business_days
    recheck_dt = next_business_day(next_ed)

    if triggered:
        status = "HOLD_BEFORE_EARNINGS"
        reason = (
            f"Raport kwartalny {next_ed.strftime('%Y-%m-%d')} (za {bdays} dni roboczych < {guard_business_days}) — "
            f"WSTRZYMAĆ przed wynikami i ocenić ponownie {recheck_dt.strftime('%Y-%m-%d')}."
        )
    else:
        status = "CLEAR"
        reason = f"Najbliższy raport {next_ed.strftime('%Y-%m-%d')} (za {bdays} dni roboczych — bezpieczny bufor)."

    return {
        "next_earnings_date": next_ed.strftime("%Y-%m-%d"),
        "last_earnings_date": last_earnings.strftime("%Y-%m-%d") if last_earnings else None,
        "business_days_until_earnings": bdays,
        "guard_triggered": triggered,
        "recheck_after_date": recheck_dt.strftime("%Y-%m-%d"),
        "status": status,
        "reason": reason,
    }


def defer_ticker(
    ticker: str,
    market: str,
    path: str,
    earnings_date_str: str,
    reason: str,
    deferred_date_str: str | None = None,
    queue_path: Path = DEFAULT_QUEUE_PATH,
) -> dict[str, Any]:
    """Add or update a stock in `data/post_earnings_queue.json` for post-earnings re-check."""
    t_up = ticker.strip().upper()
    ed = _parse_iso_date(earnings_date_str)
    recheck = next_business_day(ed)
    today_pl = datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    def_dt = _parse_iso_date(deferred_date_str) if deferred_date_str else today_pl

    entry: dict[str, Any] = {
        "ticker": t_up,
        "market": market.strip().upper(),
        "path": path.strip(),
        "deferred_at": def_dt.strftime("%Y-%m-%d"),
        "earnings_date": ed.strftime("%Y-%m-%d"),
        "recheck_on": recheck.strftime("%Y-%m-%d"),
        "reason": reason.strip(),
        "status": "deferred_before_earnings",
        "resolved_at": None,
        "post_earnings_verdict": None,
    }

    queue = load_queue(queue_path)
    replaced = False
    for idx, item in enumerate(queue):
        if (
            str(item.get("ticker", "")).upper() == t_up
            and item.get("status") == "deferred_before_earnings"
        ):
            queue[idx] = entry
            replaced = True
            break
    if not replaced:
        queue.append(entry)

    save_queue(queue, queue_path)
    logger.info(
        "[OK] Wstrzymano %s przed wynikami (%s) -> ponowna ocena w kolejce na %s.",
        t_up,
        entry["earnings_date"],
        entry["recheck_on"],
    )
    return entry


def get_due_rechecks(
    as_of_str: str | None = None,
    queue_path: Path = DEFAULT_QUEUE_PATH,
) -> list[dict[str, Any]]:
    """Return all deferred stocks ready for post-earnings evaluation (`recheck_on <= as_of`)."""
    today_pl = datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    ref_day = _parse_iso_date(as_of_str) if as_of_str else today_pl

    due: list[dict[str, Any]] = []
    for item in load_queue(queue_path):
        if item.get("status") != "deferred_before_earnings":
            continue
        recheck_raw = item.get("recheck_on")
        if not recheck_raw:
            continue
        try:
            if _parse_iso_date(str(recheck_raw)) <= ref_day:
                due.append(item)
        except ValueError:
            continue
    return due


def resolve_ticker(
    ticker: str,
    verdict: str = "Evaluated after earnings",
    resolved_date_str: str | None = None,
    queue_path: Path = DEFAULT_QUEUE_PATH,
) -> bool:
    """Mark a queued post-earnings ticker as resolved after committee re-evaluation."""
    t_up = ticker.strip().upper()
    today_pl = datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    res_dt = _parse_iso_date(resolved_date_str) if resolved_date_str else today_pl

    queue = load_queue(queue_path)
    changed = False
    for item in queue:
        if str(item.get("ticker", "")).upper() == t_up and item.get("status") == "deferred_before_earnings":
            item["status"] = "rechecked"
            item["resolved_at"] = res_dt.strftime("%Y-%m-%d")
            item["post_earnings_verdict"] = verdict
            changed = True

    if changed:
        save_queue(queue, queue_path)
        logger.info("[OK] Zamknięto kolejkę po wynikach dla %s (%s).", t_up, verdict)
    return changed


def main() -> None:
    parser = argparse.ArgumentParser(description="Earnings Guard & post-earnings queue manager.")
    parser.add_argument("--check", metavar="TICKER", help="Check live earnings date and guard status for a ticker.")
    parser.add_argument(
        "--defer",
        nargs=5,
        metavar=("TICKER", "MARKET", "PATH", "EARNINGS_DATE", "REASON"),
        help="Defer ticker to post-earnings queue (status: Wstrzymane przed wynikami).",
    )
    parser.add_argument("--due", action="store_true", help="List deferred tickers ready for post-earnings evaluation.")
    parser.add_argument("--resolve", metavar="TICKER", help="Mark a deferred ticker as rechecked after earnings.")
    parser.add_argument("--verdict", default="Evaluated after earnings", help="Optional verdict label for --resolve.")
    parser.add_argument("--as-of", help="Override reference date (YYYY-MM-DD) for --check / --due.")
    parser.add_argument("--file", type=Path, default=DEFAULT_QUEUE_PATH, help="Path to post_earnings_queue.json")
    args = parser.parse_args()

    modes = sum([bool(args.check), bool(args.defer), bool(args.due), bool(args.resolve)])
    if modes != 1:
        parser.error("Wybierz dokładnie jeden tryb: --check, --defer, --due albo --resolve.")

    if args.check:
        t = args.check.strip().upper()
        tk = yf.Ticker(t)
        info: dict[str, Any] = {}
        for attempt in range(3):
            try:
                info = tk.info or {}
                if info:
                    break
            except Exception as exc:
                logger.warning("Błąd pobierania info Yahoo dla %s (próba %d/3): %s", t, attempt + 1, exc)
                if attempt < 2:
                    time.sleep(1.5)
        ref = _parse_iso_date(args.as_of) if args.as_of else None
        res = evaluate_earnings_guard(tk, info=info, today=ref)
        print(json.dumps({"ticker": t, **res}, ensure_ascii=False, indent=2))

    elif args.defer:
        t, m, p, ed, r = args.defer
        defer_ticker(t, m, p, ed, r, queue_path=args.file)

    elif args.due:
        items = get_due_rechecks(as_of_str=args.as_of, queue_path=args.file)
        print(json.dumps(items, ensure_ascii=False, indent=2))

    elif args.resolve:
        ok = resolve_ticker(args.resolve, verdict=args.verdict, queue_path=args.file)
        if not ok:
            print(f"[INFO] Brak oczekującego wpisu dla {args.resolve.upper()} w {args.file}.", file=sys.stderr)


if __name__ == "__main__":
    main()
