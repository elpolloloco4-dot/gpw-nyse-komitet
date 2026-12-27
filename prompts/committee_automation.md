/automation Od poniedziałku do piątku o 7:30 (CRON_TZ=Europe/Warsaw, `30 7 * * 1-5`) uruchom proces komitetu inwestycyjnego GPW + NYSE/Nasdaq zgodnie z plikami w folderze @agents/:

1. Uruchom skrypt `.venv/bin/python screener.py` zgodnie z regułami @agents/1_screener.md,
   aby wygenerować `data/candidates.json`. Jeśli lista jest pusta (`[]`), zapisz
   krótką notatkę „Brak kandydatów” w `raporty/RRRR-MM-DD.md` i wyślij ten krótki
   raport przez `.venv/bin/python send_gmail.py raporty/RRRR-MM-DD.md`.
2. Dla każdej spółki z `data/candidates.json` wykonaj analizę w roli Byka
   według @agents/2_bull.md (zweryfikuj ostatnie raporty kwartalne, ESPI lub SEC 8-K/10-Q z ostatnich 90 dni).
3. Następnie przełącz się w rolę Sceptyka według @agents/3_bear.md i skrytykuj
   tezę Byka (sprawdź ryzyka value trap, jakości zysków/dywidendy, długu i insider selling).
4. Na końcu wydaj werdykt w roli Decydenta według @agents/4_judge.md. Zapisz
   pełny raport z debaty w `raporty/RRRR-MM-DD.md` (wyróżniając spółki z oceną
   minimum 7.5/10), a następnie wyślij cały raport na podłączony adres Gmail
   komendą `.venv/bin/python send_gmail.py raporty/RRRR-MM-DD.md`.
