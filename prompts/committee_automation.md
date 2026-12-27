/automation Od poniedziałku do piątku o 7:30 (CRON_TZ=Europe/Warsaw, `30 7 * * 1-5`) uruchom proces 5-agentowego komitetu inwestycyjnego GPW + NYSE/Nasdaq zgodnie z plikami w folderze @agents/:

0. **Kontekst Makro (@agents/0_macro.md):** Uruchom `.venv/bin/python macro_context.py`,
   aby wygenerować `data/macro_context.json`, i przygotuj zwięzłą 5-punktową notatkę
   o stopach (US10Y/PL10Y), walutach (EUR/PLN, USD/PLN), surowcach i sentymencie rynkowym.
1. **Selekcja i wzbogacenie (@agents/1_screener.md):** Uruchom `.venv/bin/python screener.py`,
   aby wygenerować wzbogacony plik `data/candidates.json` (twarde wykluczenia, Value/Growth,
   Smart Money, Peer Comparison, Rewizje EPS, Forensic Check, pamięć z `data/history.json`).
   Jeśli lista jest pusta (`[]`), zapisz notatkę makro + „Brak kandydatów” w `raporty/RRRR-MM-DD.md`
   i wyślij raport przez `.venv/bin/python send_gmail.py raporty/RRRR-MM-DD.md`.
2. **Analiza Byka (@agents/2_bull.md):** Dla każdej spółki z `data/candidates.json` zbuduj
   tezę na KUP w kontekście notatki makro, porównania z konkurencją, rewizji analityków,
   Smart Money oraz raportów ESPI / SEC 8-K / 10-Q z ostatnich 90 dni.
3. **Kontrola Sceptyka i Forensic Check (@agents/3_bear.md):** Skrytykuj tezę Byka —
   sprawdź obowiązkowo 4 punkty „wykrywacza kłamstw” w bilansie (OCF vs zysk netto,
   FCF Payout Ratio, rozwodnienie/SBC, zapadalność długu <12m), ryzyka makro oraz
   czerwone flagi Smart Money (RKS KNF, ESPI art. 19 MAR, SEC Form 4, Short Interest).
4. **Werdykt, Pamięć i Wysyłka (@agents/4_judge.md):** Wydaj oceny 1–10 z odniesieniem
   do wcześniejszych werdyktów z `data/history.json`. Zapisz pełny raport w `raporty/RRRR-MM-DD.md`,
   zaktualizuj pamięć komendą `.venv/bin/python history_manager.py record-from-report raporty/RRRR-MM-DD.md`,
   a na końcu wyślij cały raport na podłączony adres Gmail komendą
   `.venv/bin/python send_gmail.py raporty/RRRR-MM-DD.md`.
