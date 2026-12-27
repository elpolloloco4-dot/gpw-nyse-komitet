# Harmonogram: `CRON_TZ=Europe/Warsaw 0 10 1 * *` (1. dnia każdego miesiąca o 10:00)

Pracuj w repozytorium `elpolloloco4-dot/gpw-nyse-komitet`. Najpierw upewnij się, że istnieje środowisko Pythona (`[ -d .venv ] || (python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt)`), a następnie uruchom miesięczną pętlę audytu i samouczenia na bazie SQLite (`data/komitet.db`) zgodnie z `agents/5_auditor.md`:

1. Uruchom `.venv/bin/python monitor.py --run paper_portfolio.py -- --evaluate --json`, aby przeliczyć zwroty i Alphę vs benchmark (`WIG.WA` dla GPW, `^GSPC` dla USA) dla pozycji osiągających progi 30, 90 lub 180 dni i odczytać listę pozycji gotowych do audytu z SQLite.
2. Jeśli wynik to pusta lista (`[]`), wykonaj `.venv/bin/python db.py --checkpoint`, wypchnij ewentualne logi przebiegu i zakończ pracę bez tworzenia raportu miesięcznego.
3. Jeśli na liście znajdują się pozycje do rozliczenia, przeprowadź audyt w roli **Agenta-Audytora** (`agents/5_auditor.md`):
   - otwórz oryginalne raporty debaty (`raporty/<data_wejscia>.md`) oraz bieżący plik `agents/lessons_learned.md`,
   - dla każdej pozycji ze stratą > 10% lub Alphą < -5 p.p. wykonaj analizę post-mortem przez `/browser` (fundamenty vs zignorowany Sceptyk vs czynnik makro),
   - dopisz 1–2 konkretne, mierzalne reguły do `agents/lessons_learned.md`, pilnując limitu maksymalnie 15 aktywnych zasad (scal podobne lub usuń najstarsze),
   - dla każdej przeaudytowanej pozycji wywołaj `.venv/bin/python monitor.py --run paper_portfolio.py -- --mark-audited <id> <milestone>`,
   - zapisz zwięzły raport miesięczny w `raporty/audyt-RRRR-MM.md` (skuteczność komitetu, średnia Alpha vs WIG i vs S&P 500, wnioski i lista nowych lekcji),
   - wykonaj `.venv/bin/python db.py --checkpoint`, zapisz i wypchnij zmiany na GitHub (`git add data/komitet.db agents/lessons_learned.md raporty/ && git commit -m "Audyt miesięczny RRRR-MM" && git push`),
   - wyślij raport na podłączony adres Gmail komendą `.venv/bin/python send_gmail.py raporty/audyt-RRRR-MM.md`.
