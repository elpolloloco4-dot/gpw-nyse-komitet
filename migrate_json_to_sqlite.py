#!/usr/bin/env python3
"""One-off idempotent migration from legacy data/*.json state files to SQLite (`data/komitet.db`).

Imports existing records from:
  - data/market_regime.json        -> market_regimes
  - data/candidates.json           -> candidates
  - data/post_earnings_queue.json  -> post_earnings_queue
  - data/history.json              -> decisions_history
  - data/paper_portfolio.json      -> paper_portfolio
  - data/thesis_monitor.json       -> thesis_reviews
  - data/macro_context.json        -> price_cache (ticker='__MACRO__', cache_type='macro_snapshot')

Moves migrated JSON files (plus legacy audit_due.json / screener_audit.json) to `data/archive_json/`
as backup while leaving `watchlist.json` untouched in the project root.

CLI usage:
    python migrate_json_to_sqlite.py
    python migrate_json_to_sqlite.py --data-dir data --db data/komitet.db
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
from pathlib import Path
from typing import Any

import db

ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = ROOT_DIR / "data"

LEGACY_FILES = [
    "market_regime.json",
    "candidates.json",
    "post_earnings_queue.json",
    "history.json",
    "paper_portfolio.json",
    "thesis_monitor.json",
    "macro_context.json",
    "screener_audit.json",
    "audit_due.json",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("migrate_json_to_sqlite")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def migrate_all(
    data_dir: Path = DEFAULT_DATA_DIR,
    db_path: Path | None = None,
    archive: bool = True,
) -> dict[str, Any]:
    target_db = db.init_db(db_path or (data_dir / "komitet.db"))
    summary: dict[str, Any] = {
        "db_path": str(target_db),
        "migrated_counts": {},
        "archived_files": [],
    }

    # 1. market_regime.json
    p = data_dir / "market_regime.json"
    if p.exists():
        payload = _read_json(p)
        if isinstance(payload, dict) and payload.get("regime_us"):
            db.save_market_regime(payload, db_path=target_db)
            summary["migrated_counts"]["market_regimes"] = 1

    # 2. candidates.json (infer date from screener_audit.json or today)
    audit_date = None
    audit_p = data_dir / "screener_audit.json"
    if audit_p.exists():
        aud = _read_json(audit_p)
        if isinstance(aud, dict) and aud.get("generated_at_warsaw"):
            audit_date = str(aud["generated_at_warsaw"])[:10]

    p = data_dir / "candidates.json"
    if p.exists():
        cands = _read_json(p)
        if isinstance(cands, list) and cands:
            n = db.save_candidates(cands, run_date=audit_date or db.today_warsaw_str(), db_path=target_db)
            summary["migrated_counts"]["candidates"] = n

    # 3. post_earnings_queue.json
    p = data_dir / "post_earnings_queue.json"
    if p.exists():
        q = _read_json(p)
        if isinstance(q, list):
            for item in q:
                db.upsert_post_earnings_queue(item, db_path=target_db)
            summary["migrated_counts"]["post_earnings_queue"] = len(q)

    # 4. history.json -> decisions_history
    p = data_dir / "history.json"
    if p.exists():
        hist = _read_json(p)
        if isinstance(hist, list):
            for item in hist:
                db.upsert_decision(item, db_path=target_db)
            summary["migrated_counts"]["decisions_history"] = len(hist)

    # 5. paper_portfolio.json -> paper_portfolio
    p = data_dir / "paper_portfolio.json"
    if p.exists():
        pf = _read_json(p)
        if isinstance(pf, list):
            for pos in pf:
                db.upsert_portfolio_position(pos, db_path=target_db)
            summary["migrated_counts"]["paper_portfolio"] = len(pf)

    # 6. thesis_monitor.json -> thesis_reviews
    p = data_dir / "thesis_monitor.json"
    if p.exists():
        tm = _read_json(p)
        if isinstance(tm, dict):
            rdate = str(tm.get("generated_at_warsaw") or db.today_warsaw_str())[:10]
            positions = tm.get("positions") or []
            if positions:
                n = db.save_thesis_reviews(positions, review_date=rdate, db_path=target_db)
                summary["migrated_counts"]["thesis_reviews"] = n

    # 7. macro_context.json -> price_cache (macro_snapshot)
    p = data_dir / "macro_context.json"
    if p.exists():
        mac = _read_json(p)
        if isinstance(mac, dict) and mac.get("indicators"):
            mdate = str(mac.get("generated_at_warsaw") or db.today_warsaw_str())[:10]
            db.set_cache(
                ticker="__MACRO__",
                cache_type="macro_snapshot",
                source="migrated_json",
                payload=mac,
                date_str=mdate,
                db_path=target_db,
            )
            summary["migrated_counts"]["macro_snapshot"] = 1

    # Archive legacy JSON files to data/archive_json/
    if archive:
        archive_dir = data_dir / "archive_json"
        archive_dir.mkdir(parents=True, exist_ok=True)
        for fname in LEGACY_FILES:
            src = data_dir / fname
            if src.exists():
                dst = archive_dir / fname
                shutil.move(str(src), str(dst))
                summary["archived_files"].append(fname)

    db.checkpoint_wal(target_db)
    logger.info("Migracja zakończona: %s", json.dumps(summary, ensure_ascii=False))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate legacy data/*.json state files to SQLite data/komitet.db.")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR, help="Directory with legacy JSON files.")
    parser.add_argument("--db", type=Path, default=None, help="Target SQLite path (default: <data-dir>/komitet.db).")
    parser.add_argument("--no-archive", action="store_true", help="Keep original JSON files in place instead of moving to archive_json/.")
    args = parser.parse_args()

    res = migrate_all(data_dir=args.data_dir, db_path=args.db, archive=not args.no_archive)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
