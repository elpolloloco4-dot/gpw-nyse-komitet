#!/usr/bin/env python3
"""Execution Monitor, Immediate Failure Alerting, and Weekly Dead Man's Switch (`monitor.py`).

Two primary modes:
  1. Wrapper / Decorator for committee scripts:
     - CLI: `python monitor.py --run screener.py [-- args...]`
     - Python decorator: `@monitor.track_run("my_script")`
     Records every run into SQLite `system_runs` (duration, status OK/ERROR, processed_count,
     error_type, traceback_tail). On ANY unhandled exception or critical non-zero exit,
     immediately dispatches a priority email alert via `send_gmail.send_alert_email` with
     subject `[BŁĄD SYSTEMU] <script_name>`, error type, and the last 5 lines of traceback.

  2. Weekly Health Report (Dead Man's Switch — Fridays 18:00):
     - CLI: `python monitor.py --health-report [--dry-run]`
     Inspects the last 5 business days in `system_runs`, latest `market_regimes`, and
     scanned candidate totals, then sends a concise max-5-line health summary via Gmail.
"""

from __future__ import annotations

import argparse
import functools
import logging
import re
import subprocess
import sys
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar
from zoneinfo import ZoneInfo

import db
import send_gmail

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("monitor")

F = TypeVar("F", bound=Callable[..., Any])


def extract_last_traceback_lines(tb_text: str, max_lines: int = 5) -> str:
    """Return the last N non-empty lines of a traceback or stderr capture."""
    lines = [ln.rstrip() for ln in (tb_text or "").splitlines() if ln.strip()]
    if not lines:
        return "(brak tracebacku)"
    return "\n".join(lines[-max_lines:])


def send_failure_alert(
    script_name: str,
    error_type: str,
    error_message: str,
    traceback_tail: str,
    alert_sender: Callable[[str, str], tuple[bool, str]] | None = None,
    dry_run: bool = False,
) -> tuple[bool, str]:
    """Send immediate priority alert `[BŁĄD SYSTEMU] <script_name>` via Gmail."""
    subject = f"[BŁĄD SYSTEMU] {script_name}"
    tail_5 = extract_last_traceback_lines(traceback_tail, max_lines=5)
    body_md = (
        f"## 🚨 Krytyczny błąd wykonania: `{script_name}`\n\n"
        f"- **Czas (Warszawa):** {datetime.now(timezone.utc).astimezone(WARSAW_TZ).strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
        f"- **Błąd:** `{error_type}` — {error_message}\n\n"
        f"### Ostatnie 5 linii tracebacku\n"
        f"```text\n{tail_5}\n```\n"
    )
    if alert_sender is not None:
        return alert_sender(subject, body_md)
    return send_gmail.send_alert_email(subject=subject, body_md=body_md, dry_run=dry_run)


def _infer_processed_count_from_value(val: Any) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return max(0, val)
    if isinstance(val, (list, tuple)):
        return len(val)
    if isinstance(val, dict):
        for k in ("processed_count", "scanned_total", "monitored_count", "candidates_count", "count"):
            if isinstance(val.get(k), int):
                return int(val[k])
        if isinstance(val.get("positions"), list):
            return len(val["positions"])
    return 0


def _infer_processed_count_from_output(output: str) -> int:
    patterns = [
        r"PROCESSED_COUNT\s*=\s*(\d+)",
        r"Przeskanowano\s+(\d+)",
        r"przeskanowano\s+(\d+)",
        r"Monitorowane:\s*(\d+)",
        r"Zapisano\s+(\d+)\s+kandydat",
        r"Kandydatów:\s*(\d+)",
        r"przeanalizowano\s+(\d+)",
    ]
    for pat in patterns:
        m = re.search(pat, output)
        if m:
            return int(m.group(1))
    return 0


def track_run(
    script_name: str,
    db_path: Path | str | None = None,
    alert_sender: Callable[[str, str], tuple[bool, str]] | None = None,
    dry_run_alerts: bool = False,
    reraise: bool = True,
) -> Callable[[F], F]:
    """Decorator recording execution status in SQLite `system_runs` and alerting on exceptions."""

    def decorator(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            started_utc = db.now_utc_iso()
            t0 = time.monotonic()
            try:
                result = func(*args, **kwargs)
                dur = time.monotonic() - t0
                processed = _infer_processed_count_from_value(result)
                db.log_system_run(
                    script_name=script_name,
                    started_at_utc=started_utc,
                    finished_at_utc=db.now_utc_iso(),
                    duration_sec=dur,
                    status="OK",
                    exit_code=0,
                    processed_count=processed,
                    db_path=db_path,
                )
                return result
            except Exception as exc:
                dur = time.monotonic() - t0
                tb_full = traceback.format_exc()
                tb_tail = extract_last_traceback_lines(tb_full, max_lines=5)
                err_type = type(exc).__name__
                err_msg = str(exc) or err_type
                db.log_system_run(
                    script_name=script_name,
                    started_at_utc=started_utc,
                    finished_at_utc=db.now_utc_iso(),
                    duration_sec=dur,
                    status="ERROR",
                    exit_code=1,
                    processed_count=0,
                    error_type=err_type,
                    error_message=err_msg,
                    traceback_tail=tb_tail,
                    db_path=db_path,
                )
                send_failure_alert(
                    script_name=script_name,
                    error_type=err_type,
                    error_message=err_msg,
                    traceback_tail=tb_tail,
                    alert_sender=alert_sender,
                    dry_run=dry_run_alerts,
                )
                if reraise:
                    raise
                return None

        return wrapper  # type: ignore[return-value]

    return decorator


def run_monitored_script(
    script_path: str,
    script_args: list[str] | None = None,
    db_path: Path | str | None = None,
    alert_sender: Callable[[str, str], tuple[bool, str]] | None = None,
    dry_run_alerts: bool = False,
    ignore_alert_exit_codes: set[int] | None = None,
) -> int:
    """Execute a Python script as a subprocess, log to `system_runs`, and alert on failure."""
    resolved = Path(script_path)
    if not resolved.is_absolute():
        candidate = ROOT_DIR / resolved
        if candidate.exists():
            resolved = candidate
    script_name = resolved.name

    cmd = [sys.executable, str(resolved), *(script_args or [])]
    started_utc = db.now_utc_iso()
    t0 = time.monotonic()

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except Exception as exc:
        dur = time.monotonic() - t0
        tb_tail = extract_last_traceback_lines(traceback.format_exc(), max_lines=5)
        db.log_system_run(
            script_name=script_name,
            started_at_utc=started_utc,
            finished_at_utc=db.now_utc_iso(),
            duration_sec=dur,
            status="ERROR",
            exit_code=1,
            error_type=type(exc).__name__,
            error_message=str(exc),
            traceback_tail=tb_tail,
            db_path=db_path,
        )
        send_failure_alert(
            script_name=script_name,
            error_type=type(exc).__name__,
            error_message=str(exc),
            traceback_tail=tb_tail,
            alert_sender=alert_sender,
            dry_run=dry_run_alerts,
        )
        return 1

    dur = time.monotonic() - t0
    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)

    combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    processed = _infer_processed_count_from_output(combined)

    if proc.returncode == 0:
        db.log_system_run(
            script_name=script_name,
            started_at_utc=started_utc,
            finished_at_utc=db.now_utc_iso(),
            duration_sec=dur,
            status="OK",
            exit_code=0,
            processed_count=processed,
            db_path=db_path,
        )
        return 0

    tb_tail = extract_last_traceback_lines(proc.stderr or proc.stdout or f"Exit code {proc.returncode}", max_lines=5)
    last_line = tb_tail.splitlines()[-1] if tb_tail else f"Exit code {proc.returncode}"
    err_type = last_line.split(":")[0].strip() if ":" in last_line else f"ExitCode{proc.returncode}"

    db.log_system_run(
        script_name=script_name,
        started_at_utc=started_utc,
        finished_at_utc=db.now_utc_iso(),
        duration_sec=dur,
        status="ERROR",
        exit_code=proc.returncode,
        processed_count=processed,
        error_type=err_type,
        error_message=last_line[:300],
        traceback_tail=tb_tail,
        db_path=db_path,
    )

    ignored = ignore_alert_exit_codes or set()
    if proc.returncode not in ignored:
        send_failure_alert(
            script_name=script_name,
            error_type=err_type,
            error_message=last_line[:300],
            traceback_tail=tb_tail,
            alert_sender=alert_sender,
            dry_run=dry_run_alerts,
        )
    return proc.returncode


def last_n_business_days(ref_day: date, n: int = 5) -> list[str]:
    """Return the last N Mon-Fri dates (YYYY-MM-DD) ending on or before `ref_day`."""
    days: list[str] = []
    cur = ref_day
    while len(days) < n:
        if cur.weekday() < 5:
            days.append(cur.strftime("%Y-%m-%d"))
        cur -= timedelta(days=1)
    days.reverse()
    return days


def build_health_report(
    as_of_date: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build a concise max-5-line weekly Dead Man's Switch health summary."""
    ref_day = (
        datetime.strptime(as_of_date, "%Y-%m-%d").date()
        if as_of_date
        else datetime.now(timezone.utc).astimezone(WARSAW_TZ).date()
    )
    biz_days = last_n_business_days(ref_day, n=5)
    since_date = biz_days[0]

    runs = db.get_system_runs(since_date=since_date, limit=500, db_path=db_path)
    window_runs = [r for r in runs if r.get("run_date") in set(biz_days) or (r.get("run_date") or "") >= since_date]

    ok_runs = [r for r in window_runs if r.get("status") == "OK"]
    err_runs = [r for r in window_runs if r.get("status") == "ERROR"]
    days_with_ok = {r["run_date"] for r in ok_runs if r.get("run_date") in set(biz_days)}
    missing_days = [d for d in biz_days if d not in days_with_ok]

    scanned_total = sum(int(r.get("processed_count") or 0) for r in ok_runs)
    # Count unique candidates stored in the window as fallback/context
    with db.connect(db_path) as conn:
        row_c = conn.execute(
            "SELECT COUNT(*) AS cnt FROM candidates WHERE run_date >= ?", (since_date,)
        ).fetchone()
        candidates_count = int(row_c["cnt"]) if row_c else 0

    regime = db.get_latest_market_regime(db_path=db_path)
    if regime:
        reg_str = (
            f"GPW: {regime.get('regime_gpw')} | USA: {regime.get('regime_us')} "
            f"(VIX: {((regime.get('metrics') or {}).get('vix') or {}).get('current', 'n/a')}, "
            f"US10Y: {((regime.get('metrics') or {}).get('us10y') or {}).get('yield_pct', 'n/a')}%)"
        )
    else:
        reg_str = "brak danych w market_regimes"

    if not missing_days and not err_runs:
        continuity = f"OK — system działa bez przerw ({len(days_with_ok)}/5 dni roboczych, 0 błędów)."
    elif not missing_days:
        continuity = f"UWAGA — aktywność {len(days_with_ok)}/5 dni rob., ale wystąpiły błędy ({len(err_runs)})."
    else:
        continuity = f"PRZERWA — brak udanych przebiegów w dniach: {', '.join(missing_days)} ({len(days_with_ok)}/5 dni rob.)."

    last_run_str = f"{window_runs[0]['script_name']} ({window_runs[0]['run_date']}, {window_runs[0]['status']})" if window_runs else "brak uruchomień"

    lines = [
        f"Przebiegi (5 dni rob. {biz_days[0]}..{biz_days[-1]}): {len(ok_runs)} OK / {len(err_runs)} ERROR",
        f"Przeskanowane spółki / rekordy: {scanned_total} (kandydatów w bazie: {candidates_count})",
        f"Aktualny reżim rynkowy: {reg_str}",
        f"Ciągłość pracy (Dead Man's Switch): {continuity}",
        f"Ostatni zapisany przebieg: {last_run_str}",
    ]

    return {
        "as_of_date": ref_day.strftime("%Y-%m-%d"),
        "business_days": biz_days,
        "ok_count": len(ok_runs),
        "error_count": len(err_runs),
        "missing_days": missing_days,
        "scanned_total": scanned_total,
        "candidates_count": candidates_count,
        "continuity": continuity,
        "lines": lines,
        "text": "\n".join(lines),
    }


def send_health_report(
    as_of_date: str | None = None,
    db_path: Path | str | None = None,
    alert_sender: Callable[[str, str], tuple[bool, str]] | None = None,
    dry_run: bool = False,
) -> tuple[dict[str, Any], bool, str]:
    report = build_health_report(as_of_date=as_of_date, db_path=db_path)
    subject = f"[Komitet GPW+NYSE] Raport Zdrowia Systemu ({report['as_of_date']})"
    if alert_sender is not None:
        ok, detail = alert_sender(subject, report["text"])
    else:
        ok, detail = send_gmail.send_alert_email(subject=subject, body_md=report["text"], dry_run=dry_run)
    return report, ok, detail


def main() -> None:
    parser = argparse.ArgumentParser(description="Execution monitor, failure alerter & Dead Man's Switch.")
    parser.add_argument("--run", metavar="SCRIPT", help="Run target Python script with monitoring & failure alerts.")
    parser.add_argument("--health-report", action="store_true", help="Send weekly max-5-line Dead Man's Switch report.")
    parser.add_argument("--as-of", help="Override reference date (YYYY-MM-DD) for --health-report.")
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db.")
    parser.add_argument("--dry-run", action="store_true", help="Preview email alerts without sending via Gmail.")
    parser.add_argument("script_args", nargs=argparse.REMAINDER, help="Arguments passed through to --run script.")
    args = parser.parse_args()

    if bool(args.run) == bool(args.health_report):
        parser.error("Wybierz dokładnie jeden tryb: --run <script.py> albo --health-report.")

    if args.run:
        forwarded = list(args.script_args)
        if forwarded and forwarded[0] == "--":
            forwarded = forwarded[1:]
        rc = run_monitored_script(
            script_path=args.run,
            script_args=forwarded,
            db_path=args.db,
            dry_run_alerts=args.dry_run,
        )
        sys.exit(rc)

    if args.health_report:
        report, ok, detail = send_health_report(
            as_of_date=args.as_of,
            db_path=args.db,
            dry_run=args.dry_run,
        )
        print(report["text"])
        if not ok:
            print(f"[BŁĄD] Wysyłka raportu zdrowia nie powiodła się: {detail}", file=sys.stderr)
            sys.exit(1)
        print(f"[OK] Raport zdrowia: {detail}")


if __name__ == "__main__":
    main()
