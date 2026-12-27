#!/usr/bin/env python3
"""Send the full investment committee Markdown report via the Antigravity Gmail plugin CLI.

Usage:
    python send_gmail.py raporty/2026-12-27.md
    python send_gmail.py raporty/2026-12-27.md --dry-run
    python send_gmail.py raporty/2026-12-27.md --to custom@example.com
    python send_gmail.py raporty/2026-12-27.md --draft

Features:
- Auto-detects the connected Gmail account address via `gmail readonly sendas --json`
  unless `--to` or `GMAIL_TO` (in `.env` / environment) is specified.
- Renders Markdown (including pipe tables) into Gmail-safe HTML with inline CSS so
  tables render with clean borders, padding, and color badges.
- Automatically falls back to `gmail mutate create-draft` when `AGY_UNATTENDED` is set
  or `--draft` is requested.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import markdown
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_SUBJECT_PREFIX = "[Komitet GPW+NYSE]"


def detect_connected_gmail(gmail_bin: str = "gmail") -> str | None:
    """Query `gmail readonly sendas --json` to get the user's primary connected Gmail address."""
    try:
        proc = subprocess.run(
            [gmail_bin, "readonly", "sendas", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        entries = json.loads(proc.stdout)
        if isinstance(entries, list):
            for entry in entries:
                if entry.get("isPrimary") and entry.get("sendAsEmail"):
                    return str(entry["sendAsEmail"]).strip()
            for entry in entries:
                if entry.get("isDefault") and entry.get("sendAsEmail"):
                    return str(entry["sendAsEmail"]).strip()
            for entry in entries:
                if entry.get("sendAsEmail"):
                    return str(entry["sendAsEmail"]).strip()
    except Exception:
        return None
    return None


def derive_subject(report_path: Path, md_text: str, prefix: str = DEFAULT_SUBJECT_PREFIX) -> str:
    """Build an informative subject line for daily, monthly audit, or broken-thesis alert reports."""
    broken_alert = "złamana teza" in md_text.lower()

    audit_match = re.search(r"audyt-(\d{4}-\d{2})", report_path.name.lower())
    if audit_match:
        return f"{prefix} Audyt Miesięczny {audit_match.group(1)} (Paper Portfolio)"

    date_match = re.search(r"(\d{4}-\d{2}-\d{2})", report_path.name)
    date_str = date_match.group(1) if date_match else report_path.stem

    if report_path.name.lower().startswith("straznik-"):
        if broken_alert:
            return f"{prefix} 🚨 ZŁAMANA TEZA — ROZWAŻ WYJŚCIE ({date_str})"
        return f"{prefix} Strażnik Tezy {date_str} — Tezy obowiązują"

    if "brak kandydat" in md_text.lower():
        base = f"{prefix} {date_str} — Brak kandydatów"
        return f"{base} | 🚨 ZŁAMANA TEZA" if broken_alert else base

    passed_count = len(re.findall(r"\*\*PRZECHODZI\*\*", md_text))
    held_count = len(re.findall(r"Wstrzymane przed wynikami", md_text))
    if passed_count == 1:
        summary = "1 okazja (>=7.5/10)"
    elif 2 <= passed_count <= 4:
        summary = f"{passed_count} okazje (>=7.5/10)"
    elif passed_count >= 5:
        summary = f"{passed_count} okazji (>=7.5/10)"
    else:
        summary = "Brak okazji (>=7.5/10)"

    if held_count > 0:
        summary += f", {held_count} wstrzymane przed wynikami"

    subj = f"{prefix} {date_str} — {summary}"
    if broken_alert:
        subj = f"🚨 ZŁAMANA TEZA | {subj}"
    return subj


def _inject_inline_styles(html_body: str) -> str:
    """Apply Gmail-compatible inline CSS to tables, headings, links, and verdict badges."""
    replacements = [
        (
            "<table>",
            '<table style="border-collapse:collapse;width:100%;margin:14px 0 20px 0;'
            'font-size:13px;border:1px solid #d0d7de;">',
        ),
        (
            "<thead>",
            '<thead style="background-color:#f0f4f8;">',
        ),
        (
            "<th>",
            '<th style="border:1px solid #d0d7de;padding:8px 10px;text-align:left;'
            'font-weight:600;color:#1f2937;">',
        ),
        (
            '<th style="text-align: right;">',
            '<th style="border:1px solid #d0d7de;padding:8px 10px;text-align:right;'
            'font-weight:600;color:#1f2937;">',
        ),
        (
            "<td>",
            '<td style="border:1px solid #d0d7de;padding:8px 10px;color:#1f2937;">',
        ),
        (
            '<td style="text-align: right;">',
            '<td style="border:1px solid #d0d7de;padding:8px 10px;text-align:right;'
            'color:#1f2937;white-space:nowrap;">',
        ),
        (
            "<h1>",
            '<h1 style="margin:0 0 12px 0;font-size:21px;color:#0f172a;'
            'border-bottom:2px solid #2563eb;padding-bottom:8px;">',
        ),
        (
            "<h2>",
            '<h2 style="margin:24px 0 10px 0;font-size:17px;color:#1e3a8a;'
            'border-bottom:1px solid #e2e8f0;padding-bottom:4px;">',
        ),
        (
            "<h3>",
            '<h3 style="margin:14px 0 6px 0;font-size:14px;color:#334155;">',
        ),
        (
            "<hr />",
            '<hr style="border:none;border-top:1px solid #e2e8f0;margin:20px 0;" />',
        ),
        (
            "<code>",
            '<code style="background:#f1f5f9;padding:1px 5px;border-radius:3px;'
            'font-family:monospace;font-size:12px;color:#0f2937;">',
        ),
        (
            "<strong>PRZECHODZI</strong>",
            '<span style="background:#dcfce7;color:#166534;padding:2px 7px;'
            'border-radius:4px;font-weight:700;font-size:12px;">PRZECHODZI</span>',
        ),
        (
            "<strong>ZŁAMANA TEZA — ROZWAŻ WYJŚCIE</strong>",
            '<span style="background:#fee2e2;color:#991b1b;padding:2px 7px;'
            'border-radius:4px;font-weight:700;font-size:12px;">ZŁAMANA TEZA — ROZWAŻ WYJŚCIE</span>',
        ),
        (
            "REGIME_BLOCK_GROWTH",
            '<span style="background:#fee2e2;color:#991b1b;padding:2px 7px;'
            'border-radius:4px;font-weight:700;font-size:12px;">REGIME_BLOCK_GROWTH</span>',
        ),
        (
            "Wstrzymane przed wynikami",
            '<span style="background:#fef3c7;color:#92400e;padding:2px 7px;'
            'border-radius:4px;font-weight:700;font-size:12px;">Wstrzymane przed wynikami</span>',
        ),
        (
            "RISK_ON",
            '<span style="background:#dcfce7;color:#166534;padding:1px 6px;'
            'border-radius:4px;font-weight:700;font-size:12px;">RISK_ON</span>',
        ),
        (
            "NEUTRAL",
            '<span style="background:#fef3c7;color:#92400e;padding:1px 6px;'
            'border-radius:4px;font-weight:700;font-size:12px;">NEUTRAL</span>',
        ),
        (
            "RISK_OFF",
            '<span style="background:#fee2e2;color:#991b1b;padding:1px 6px;'
            'border-radius:4px;font-weight:700;font-size:12px;">RISK_OFF</span>',
        ),
        (
            "Odrzucono",
            '<span style="background:#f1f5f9;color:#475569;padding:2px 7px;'
            'border-radius:4px;font-weight:600;font-size:12px;">Odrzucono</span>',
        ),
    ]
    styled = html_body
    for old, new in replacements:
        styled = styled.replace(old, new)
    styled = re.sub(
        r"<a href=",
        '<a style="color:#2563eb;text-decoration:underline;" href=',
        styled,
    )
    return styled


def render_report_html(md_text: str) -> str:
    """Convert Markdown report into a full Gmail-friendly HTML document with inline CSS."""
    raw_html = markdown.markdown(
        md_text,
        extensions=["tables", "fenced_code", "sane_lists"],
    )
    styled_body = _inject_inline_styles(raw_html)
    return (
        '<!DOCTYPE html><html><body style="margin:0;padding:16px;'
        'background-color:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'
        '\'Segoe UI\',Roboto,Arial,sans-serif;font-size:14px;line-height:1.55;'
        'color:#1f2937;">'
        '<div style="max-width:780px;margin:0 auto;background:#ffffff;'
        'border:1px solid #e2e8f0;border-radius:8px;padding:24px 28px;">'
        f"{styled_body}"
        '<p style="margin-top:24px;padding-top:12px;border-top:1px solid #e2e8f0;'
        'font-size:12px;color:#64748b;">'
        "Wygenerowano automatycznie przez Komitet Inwestycyjny GPW + NYSE/Nasdaq "
        "(wtyczka Gmail w Google Antigravity). Materiał analityczny — nie stanowi "
        "rekomendacji inwestycyjnej."
        "</p></div></body></html>"
    )


def send_via_gmail_cli(
    to_email: str,
    subject: str,
    html_content: str,
    attach_file: Path | None = None,
    as_draft: bool = False,
    gmail_bin: str = "gmail",
) -> tuple[bool, str]:
    """Invoke the preinstalled `gmail` CLI to send (or draft) the HTML report."""
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".html", prefix="komitet_report_", encoding="utf-8", delete=False
    ) as tmp:
        tmp.write(html_content)
        tmp_path = Path(tmp.name)

    try:
        if as_draft:
            cmd = [
                gmail_bin,
                "mutate",
                "create-draft",
                "--to",
                to_email,
                "--subject",
                subject,
                "--body-file",
                str(tmp_path),
                "--html",
            ]
            if attach_file is not None:
                cmd.extend(["--file", str(attach_file)])
        elif attach_file is not None:
            cmd = [
                gmail_bin,
                "mutate",
                "send-with-attachment",
                "--to",
                to_email,
                "--subject",
                subject,
                "--body-file",
                str(tmp_path),
                "--html",
                "--file",
                str(attach_file),
            ]
        else:
            cmd = [
                gmail_bin,
                "mutate",
                "send",
                "--to",
                to_email,
                "--subject",
                subject,
                "--body-file",
                str(tmp_path),
                "--html",
            ]

        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0:
            return True, output or "OK"
        return False, output or f"Exit code {proc.returncode}"
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def send_alert_email(
    subject: str,
    body_md: str,
    to_email: str | None = None,
    as_draft: bool | None = None,
    dry_run: bool = False,
    gmail_bin: str = "gmail",
) -> tuple[bool, str]:
    """Send a standalone Markdown alert/health message via the connected Antigravity Gmail plugin."""
    load_dotenv(ROOT_DIR / ".env")
    recipient = (to_email or os.getenv("GMAIL_TO", "")).strip()
    if not recipient and not dry_run:
        detected = detect_connected_gmail(gmail_bin=gmail_bin)
        if detected:
            recipient = detected

    use_draft = bool(as_draft) if as_draft is not None else bool(os.getenv("AGY_UNATTENDED", "").strip())
    html_content = render_report_html(body_md)

    if dry_run:
        return True, f"[DRY-RUN] to={recipient or '(auto)'} | subject={subject} | html={len(html_content)}B"

    if not recipient:
        return False, "Brak wykrytego adresu odbiorcy Gmail (ustaw GMAIL_TO lub podłącz wtyczkę Gmail)."

    return send_via_gmail_cli(
        to_email=recipient,
        subject=subject,
        html_content=html_content,
        as_draft=use_draft,
        gmail_bin=gmail_bin,
    )


def main() -> None:
    load_dotenv(ROOT_DIR / ".env")

    parser = argparse.ArgumentParser(
        description="Send full Markdown committee report via Antigravity Gmail plugin."
    )
    parser.add_argument("report_file", help="Path to Markdown report (e.g. raporty/2026-12-27.md)")
    parser.add_argument("--to", dest="to_email", help="Recipient email (defaults to connected Gmail)")
    parser.add_argument("--subject", help="Custom email subject (auto-generated if omitted)")
    parser.add_argument(
        "--attach-md",
        action="store_true",
        help="Also attach the original .md file",
    )
    parser.add_argument(
        "--draft",
        action="store_true",
        help="Create a Gmail draft instead of sending immediately",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render HTML and preview metadata without calling `gmail mutate`",
    )
    args = parser.parse_args()

    report_path = Path(args.report_file)
    if not report_path.exists():
        print(f"[BŁĄD] Plik raportu nie istnieje: {report_path}", file=sys.stderr)
        sys.exit(1)

    md_text = report_path.read_text(encoding="utf-8").strip()
    if not md_text:
        print("[BŁĄD] Plik raportu jest pusty.", file=sys.stderr)
        sys.exit(1)

    subject_prefix = os.getenv("GMAIL_SUBJECT_PREFIX", DEFAULT_SUBJECT_PREFIX).strip() or DEFAULT_SUBJECT_PREFIX
    subject = args.subject or derive_subject(report_path, md_text, prefix=subject_prefix)
    html_content = render_report_html(md_text)

    to_email = (args.to_email or os.getenv("GMAIL_TO", "")).strip()
    if not to_email:
        detected = detect_connected_gmail()
        if detected:
            to_email = detected

    unattended = bool(os.getenv("AGY_UNATTENDED", "").strip())
    as_draft = args.draft or unattended

    if args.dry_run:
        print("=== [DRY-RUN] PODGLĄD WYSYŁKI RAPORTU (Wtyczka Gmail) ===")
        print(f"Odbiorca : {to_email or '(wykrywany automatycznie z wtyczki Gmail)'}")
        print(f"Temat    : {subject}")
        print(f"Tryb     : {'create-draft' if as_draft else 'send'} (HTML: {len(html_content)} znaków)")
        print(f"Załącznik: {report_path if args.attach_md else 'brak'}")
        print("[DRY-RUN] Wiadomość NIE została wysłana.")
        return

    if not to_email:
        print(
            "[BŁĄD] Nie udało się wykryć adresu odbiorcy. Podaj --to <email>, ustaw GMAIL_TO "
            "albo upewnij się, że wtyczka Gmail jest podłączona (`gmail auth status`).",
            file=sys.stderr,
        )
        sys.exit(1)

    ok, detail = send_via_gmail_cli(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        attach_file=report_path if args.attach_md else None,
        as_draft=as_draft,
    )
    if ok:
        action_label = "Szkic utworzony w Gmailu" if as_draft else "Raport wysłany przez Gmail"
        print(f"[OK] {action_label} -> {to_email} | Temat: {subject}")
        if detail and detail != "OK":
            print(detail)
    else:
        print(f"[BŁĄD] Wysyłka przez wtyczkę Gmail nie powiodła się: {detail}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
