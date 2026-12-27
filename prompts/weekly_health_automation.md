# Harmonogram: `CRON_TZ=Europe/Warsaw 0 18 * * 5` (Piątek o 18:00 — Dead Man's Switch)

Pracuj w repozytorium `elpolloloco4-dot/gpw-nyse-komitet`. Upewnij się, że istnieje środowisko Pythona (`[ -d .venv ] || (python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt)`), a następnie:

1. Uruchom tygodniowy raport zdrowia systemu (Dead Man's Switch):
   ```bash
   .venv/bin/python monitor.py --health-report
   ```
   Skrypt sprawdza ostatnie 5 dni roboczych w tabeli `system_runs` w `data/komitet.db`, zlicza udane i nieudane przebiegi oraz przeskanowane spółki, odczytuje bieżący reżim GPW/USA z `market_regimes` i wysyła zwięzłą wiadomość (max 5 linijek) na podłączony adres Gmail przez `send_gmail.py`.
2. Jeśli wykryto przerwy lub błędy krytyczne w ostatnich 5 dniach roboczych, dołącz na końcu odpowiedzi krótkie zalecenie diagnostyczne na podstawie `.venv/bin/python db.py --dump-today --section runs`.
