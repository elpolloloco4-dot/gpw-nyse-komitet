#!/usr/bin/env python3
"""Persistent historical committee memory (`data/history.json`).

Allows Agent-Decydent (4_judge.md) to track previously evaluated stocks and detect
thesis changes over time (e.g. previously rejected at 6.5/10 on valuation -> now
upgraded to 8.0/10 after a 9% pullback and strong ESPI/10-Q report).

Usage:
    python history_manager.py record --date 2026-12-27 --ticker MU --name "Micron" \\
        --market NASDAQ --path Growth --price 760.19 --currency USD --score 7.8 \\
        --verdict PRZECHODZI --reason "Rekordowy Q1 FY27 i backlog $172 mld"
    python history_manager.py record-from-report raporty/2026-12-27.md
    python history_manager.py lookup MU NVDA ALR.WA
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_HISTORY_PATH = ROOT_DIR / "data" / "history.json"


def load_history(path: Path = DEFAULT_HISTORY_PATH) -> list[dict[str, Any]]:
    """Load list of past committee verdicts from JSON file."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(records: list[dict[str, Any]], path: Path = DEFAULT_HISTORY_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep chronologically sorted by date, then ticker
    ordered = sorted(records, key=lambda r: (str(r.get("date", "")), str(r.get("ticker", ""))))
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2), encoding="utf-8")


def upsert_record(record: dict[str, Any], path: Path = DEFAULT_HISTORY_PATH) -> list[dict[str, Any]]:
    """Insert or update a (date, ticker) record in history.json."""
    records = load_history(path)
    key = (str(record["date"]), str(record["ticker"]).upper())
    normalized = dict(record)
    normalized["ticker"] = str(record["ticker"]).upper()

    replaced = False
    for idx, existing in enumerate(records):
        if (str(existing.get("date")), str(existing.get("ticker", "")).upper()) == key:
            records[idx] = normalized
            replaced = True
            break
    if not replaced:
        records.append(normalized)

    save_history(records, path)
    return records


def get_ticker_history_context(
    ticker: str,
    current_price: float | None = None,
    exclude_date: str | None = None,
    path: Path = DEFAULT_HISTORY_PATH,
) -> dict[str, Any] | None:
    """Return structured historical context for a ticker (last review + price delta)."""
    t_upper = ticker.upper()
    matches = [
        r for r in load_history(path)
        if str(r.get("ticker", "")).upper() == t_upper
        and (exclude_date is None or str(r.get("date")) != exclude_date)
    ]
    if not matches:
        return None

    matches.sort(key=lambda r: str(r.get("date", "")))
    last = matches[-1]
    last_price = last.get("price")
    delta_pct: float | None = None
    if current_price is not None and last_price is not None:
        try:
            lp = float(last_price)
            if lp > 0:
                delta_pct = round(((float(current_price) - lp) / lp) * 100.0, 2)
        except (ValueError, TypeError):
            pass

    return {
        "total_previous_reviews": len(matches),
        "last_date": last.get("date"),
        "last_price": last_price,
        "currency": last.get("currency"),
        "price_change_since_last_review_pct": delta_pct,
        "last_score": last.get("score"),
        "last_verdict": last.get("verdict"),
        "last_reason": last.get("reason"),
        "recent_reviews": matches[-3:],
    }


def _parse_polish_float(token: str) -> float | None:
    cleaned = re.sub(r"[^\d,.\-]", "", token).replace(",", ".")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_report_verdicts(report_path: Path) -> list[dict[str, Any]]:
    """Extract verdict records from a standard `raporty/RRRR-MM-DD.md` committee report."""
    text = report_path.read_text(encoding="utf-8")
    date_match = re.search(r"(\d{4}-\d{2}-\d{2})", report_path.name)
    report_date = date_match.group(1) if date_match else datetime.now(timezone.utc).strftime("%Y-%m-%d")

    records: list[dict[str, Any]] = []
    # Parse summary markdown table rows: | **TICKER** | Name | Market | Path | Price Cur | 30d | **Score / 10** | Verdict |
    for line in text.splitlines():
        if not line.strip().startswith("|") or "---" in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 8:
            continue
        ticker_clean = re.sub(r"[*`]", "", cells[0]).strip()
        if not ticker_clean or ticker_clean.lower() == "ticker":
            continue

        name_clean = re.sub(r"\*.*?\*", "", cells[1]).strip()
        market_clean = cells[2].strip()
        path_clean = cells[3].strip()

        price_parts = cells[4].split()
        price_val = _parse_polish_float(price_parts[0]) if price_parts else None
        currency = price_parts[1] if len(price_parts) > 1 else ""

        score_match = re.search(r"(\d+[.,]\d+|\d+)\s*/\s*10", cells[6])
        score_val = float(score_match.group(1).replace(",", ".")) if score_match else None
        verdict_clean = re.sub(r"[*`]", "", cells[7]).strip()

        # Extract short rationale from the ticker's Judge section if present
        reason = f"Werdykt: {verdict_clean} ({score_val}/10)"
        sec_pattern = rf"##\s+\d+\.\s+{re.escape(ticker_clean)}\b.*?(?=\n##\s+\d+\.|\Z)"
        sec_match = re.search(sec_pattern, text, flags=re.DOTALL)
        if sec_match:
            sec_text = sec_match.group(0)
            judge_lines = re.findall(r"-\s+\*\*(?:Fundamenty|Wycena|Odporność)[^:]*:\*\*\s+`[^`]+`\s+\(([^)]+)\)", sec_text)
            if judge_lines:
                reason = "; ".join(judge_lines[:2])[:220]

        records.append(
            {
                "date": report_date,
                "ticker": ticker_clean.upper(),
                "name": name_clean,
                "market": market_clean,
                "path": path_clean,
                "price": price_val,
                "currency": currency,
                "score": score_val,
                "verdict": verdict_clean,
                "reason": reason,
            }
        )
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage committee historical memory (data/history.json).")
    parser.add_argument("--file", type=Path, default=DEFAULT_HISTORY_PATH, help="Path to history.json")
    sub = parser.add_subparsers(dest="command", required=True)

    p_rec = sub.add_parser("record", help="Add or update a single verdict record")
    p_rec.add_argument("--date", required=True, help="YYYY-MM-DD")
    p_rec.add_argument("--ticker", required=True)
    p_rec.add_argument("--name", default="")
    p_rec.add_argument("--market", required=True)
    p_rec.add_argument("--path", required=True)
    p_rec.add_argument("--price", type=float, required=True)
    p_rec.add_argument("--currency", default="")
    p_rec.add_argument("--score", type=float, required=True)
    p_rec.add_argument("--verdict", required=True, choices=["PRZECHODZI", "Odrzucono"])
    p_rec.add_argument("--reason", required=True)

    p_rep = sub.add_parser("record-from-report", help="Parse and record all verdicts from a Markdown report")
    p_rep.add_argument("report_file", type=Path)

    p_look = sub.add_parser("lookup", help="Show previous committee history for given tickers")
    p_look.add_argument("tickers", nargs="+")

    args = parser.parse_args()

    if args.command == "record":
        rec = {
            "date": args.date,
            "ticker": args.ticker.upper(),
            "name": args.name or args.ticker.upper(),
            "market": args.market,
            "path": args.path,
            "price": args.price,
            "currency": args.currency,
            "score": args.score,
            "verdict": args.verdict,
            "reason": args.reason,
        }
        all_recs = upsert_record(rec, path=args.file)
        print(f"[OK] Zapisano {rec['ticker']} ({rec['date']}, {rec['score']}/10, {rec['verdict']}). Łącznie wpisów: {len(all_recs)}")

    elif args.command == "record-from-report":
        if not args.report_file.exists():
            print(f"[BŁĄD] Raport nie istnieje: {args.report_file}", file=sys.stderr)
            sys.exit(1)
        parsed = parse_report_verdicts(args.report_file)
        if not parsed:
            print(f"[INFO] Brak wierszy werdyktów w raporcie {args.report_file}.")
            return
        for rec in parsed:
            upsert_record(rec, path=args.file)
        print(f"[OK] Dopisano/zaktualizowano {len(parsed)} spółek z {args.report_file} do {args.file}.")

    elif args.command == "lookup":
        for t in args.tickers:
            ctx = get_ticker_history_context(t, path=args.file)
            if not ctx:
                print(f"{t.upper()}: brak w historii komitetu")
            else:
                print(
                    f"{t.upper()}: ostatnio {ctx['last_date']} | {ctx['last_price']} {ctx.get('currency', '')} "
                    f"| {ctx['last_score']}/10 ({ctx['last_verdict']}) | {ctx['last_reason']}"
                )


if __name__ == "__main__":
    main()
