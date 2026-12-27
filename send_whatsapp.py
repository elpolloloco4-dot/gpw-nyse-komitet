#!/usr/bin/env python3
"""WhatsApp alert sender via CallMeBot API.

Usage:
    python send_whatsapp.py <plik_alertu>
    python send_whatsapp.py <plik_alertu> --dry-run
    python send_whatsapp.py --text "Krótki alert testowy" --dry-run

Requires CALLMEBOT_PHONE and CALLMEBOT_APIKEY in `.env` (unless `--dry-run` is used).
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
CALLMEBOT_ENDPOINT = "https://api.callmebot.com/whatsapp.php"
DEFAULT_MAX_CHARS = 1200


def mask_phone(phone: str) -> str:
    """Return phone number with middle digits masked for safe logging."""
    cleaned = phone.strip()
    if len(cleaned) <= 5:
        return "***"
    return f"{cleaned[:3]}***{cleaned[-3:]}"


def prepare_message(text: str, max_chars: int = DEFAULT_MAX_CHARS) -> str:
    """Normalize whitespace and enforce WhatsApp character limit cleanly."""
    msg = text.strip()
    if len(msg) <= max_chars:
        return msg
    suffix = "\n[...]"
    return msg[: max_chars - len(suffix)].rstrip() + suffix


def send_callmebot_message(
    phone: str,
    apikey: str,
    message: str,
    timeout: int = 20,
    retries: int = 2,
) -> tuple[bool, str]:
    """Send a WhatsApp message via CallMeBot HTTP GET API."""
    params = {
        "phone": phone.strip(),
        "text": message,
        "apikey": apikey.strip(),
    }
    last_error = ""
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(CALLMEBOT_ENDPOINT, params=params, timeout=timeout)
            body = resp.text.strip()
            body_lower = body.lower()
            if resp.status_code == 200 and "error" not in body_lower and "apikey is invalid" not in body_lower:
                return True, body or "Message queued"
            last_error = f"HTTP {resp.status_code}: {body[:200]}"
        except requests.RequestException as exc:
            last_error = f"{type(exc).__name__}: {exc}"

        if attempt < retries:
            time.sleep(2)

    return False, last_error


def main() -> None:
    load_dotenv(ROOT_DIR / ".env")

    parser = argparse.ArgumentParser(description="Send investment committee alert to WhatsApp via CallMeBot.")
    parser.add_argument("alert_file", nargs="?", help="Path to alert text/markdown file")
    parser.add_argument("--text", help="Direct alert text (alternative to file path)")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview formatted message without calling CallMeBot API",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=int(os.getenv("WHATSAPP_MAX_CHARS", str(DEFAULT_MAX_CHARS))),
        help=f"Maximum message length (default: {DEFAULT_MAX_CHARS})",
    )
    args = parser.parse_args()

    if args.text:
        raw_text = args.text
    elif args.alert_file:
        alert_path = Path(args.alert_file)
        if not alert_path.exists():
            print(f"[BŁĄD] Plik alertu nie istnieje: {alert_path}", file=sys.stderr)
            sys.exit(1)
        raw_text = alert_path.read_text(encoding="utf-8")
    else:
        print("[BŁĄD] Podaj ścieżkę do pliku alertu lub opcję --text.", file=sys.stderr)
        sys.exit(1)

    message = prepare_message(raw_text, max_chars=args.max_chars)
    if not message:
        print("[BŁĄD] Treść alertu jest pusta.", file=sys.stderr)
        sys.exit(1)

    phone = os.getenv("CALLMEBOT_PHONE", "").strip()
    apikey = os.getenv("CALLMEBOT_APIKEY", "").strip()

    if args.dry_run:
        print("=== [DRY-RUN] PODGLĄD ALERTU WHATSAPP (CallMeBot) ===")
        print(f"Odbiorca : {mask_phone(phone) if phone else '(nie skonfigurowano CALLMEBOT_PHONE)'}")
        print(f"Długość  : {len(message)} / {args.max_chars} znaków")
        print("-" * 55)
        print(message)
        print("-" * 55)
        print("[DRY-RUN] Wiadomość NIE została wysłana.")
        return

    if not phone or not apikey:
        print(
            "[BŁĄD] Brak CALLMEBOT_PHONE lub CALLMEBOT_APIKEY w pliku .env.\n"
            "Skopiuj .env.example do .env i uzupełnij dane z CallMeBot, lub uruchom z flagą --dry-run.",
            file=sys.stderr,
        )
        sys.exit(1)

    ok, detail = send_callmebot_message(phone=phone, apikey=apikey, message=message)
    if ok:
        print(f"[OK] Alert wysłany na WhatsApp ({mask_phone(phone)}, {len(message)} znaków).")
    else:
        print(f"[BŁĄD] Wysyłka przez CallMeBot nie powiodła się: {detail}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
