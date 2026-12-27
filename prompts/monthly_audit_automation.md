# Harmonogram: `CRON_TZ=Europe/Warsaw 0 10 1 * *` (1. dnia każdego miesiąca o 10:00)

Pracuj w repozytorium `elpolloloco4-dot/gpw-nyse-komitet`. Najpierw upewnij się, że istnieje środowisko Pythona (`[ -d .venv ] || (python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt)`), a następnie uruchom miesięczną pętlę audytu i samouczenia zgodnie z `agents/5_auditor.md`:

1. Uruchom `.venv/bin/python paper_portfolio.py --evaluate`, aby przeliczyć zwroty i Alphę vs benchmark (`WIG.WA` dla GPW, `^GSPC` dla USA) dla pozycji osiągających progi 30, 90 lub 180 dni i wygenerować `data/audit_due.json`.
2. Jeśli `data/audit_due.json` jest puste (`[]`), wypchnij ewentualne aktualizacje i zakończ pracę bez tworzenia raportu miesięcznego.
3. Jeśli w `data/audit_due.json` znajdują się pozycje do rozliczenia, przeprowadź audyt w roli **Agenta-Audytora** (`agents/5_auditor.md`):
   - otwórz oryginalne raporty debaty (`raporty/<data_wejscia>.md`) oraz bieżący plik `agents/lessons_learned.md`,
   - dla każdej pozycji ze stratą > 10% lub Alphą < -5 p.p. wykonaj analizę post-mortem przez `/browser` (fundamenty vs zignorowany Sceptyk vs czynnik makro),
   - dopisz 1–2 konkretne, mierzalne reguły do `agents/lessons_learned.md`, pilnując limitu maksymalnie 15 aktywnych zasad (scal podobne lub usuń najstarsze),
   - dla każdej przeaudytowanej pozycji wywołaj `.venv/bin/python paper_portfolio.py --mark-audited <id> <milestone>`,
   - zapisz zwięzły raport miesięczny w `raporty/audyt-RRRR-MM.md` (skuteczność komitetu, średnia Alpha vs WIG i vs S&P 500, wnioski i lista nowych lekcji),
   - zapisz i wypchnij zmiany na GitHub (`git add data/paper_portfolio.json data/audit_due.json agents/lessons_learned.md raporty/ && git commit -m "Audyt miesięczny RRRR-MM" && git push`),
   - wyślij raport na podłączony adres Gmail komendą `.venv/bin/python send_gmail.py raporty/audyt-RRRR-MM.md`.
