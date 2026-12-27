# GPW + NYSE/Nasdaq Komitet Inwestycyjny (v2 — 5 Agentów)

Automatyczny system **5 agentów** do wyszukiwania okazji inwestycyjnych (**Value / Dywidenda** oraz **Growth**) na GPW i NYSE/Nasdaq, wzbogacony o kontekst makro, sygnały Smart Money, porównanie z branżą, rewizje EPS, audyt bilansu (*Forensic Check*), pamięć historyczną komitetu oraz wysyłkę pełnego dziennego raportu HTML przez **wtyczkę Gmail**.

## Architektura projektu

```text
gpw-nyse-komitet/
├── .env.example                # Opcjonalne nadpisania (GMAIL_TO, prefiks tematu)
├── watchlist.json              # Twój portfel / obserwowane spółki (53 spółki GPW + USA)
├── macro_context.py            # Agent 0: pobiera stopy, waluty, surowce, VIX -> data/macro_context.json
├── screener.py                 # Agent 1: skaner GPW + NYSE/Nasdaq (Value + Growth + bonusy)
├── enrichment.py               # Moduł wzbogacania: Smart Money, Peers, Rewizje EPS, Forensic Check
├── history_manager.py          # Pamięć historyczna komitetu (data/history.json)
├── send_gmail.py               # Wysyłka pełnego raportu HTML przez wtyczkę Gmail (`gmail` CLI)
├── config/
│   ├── exclusions.json         # Twarde wykluczenia: Chiny/HK/VIE/ADR + wczesny biotech
│   └── universe_seed.json      # Uniwersum spółek GPW (WIG20/mWIG40/sWIG80) + USA
├── data/
│   ├── macro_context.json      # Dane makro dla Agenta 0
│   ├── candidates.json         # Wyjście Agenta 1 (max 3–5 wzbogaconych spółek lub [])
│   ├── screener_audit.json     # Audyt skanowania (wykluczenia, peer snapshots, statystyki)
│   └── history.json            # Pamięć historyczna wszystkich ocen komitetu
├── agents/
│   ├── 0_macro.md              # Agent-Makro: 5-punktowy kontekst stóp/walut/surowców
│   ├── 1_screener.md           # Agent-Screener: Value/Growth + filtry bonusowe
│   ├── 2_bull.md               # Agent-Byk: teza KUP + Peers + Rewizje EPS + Smart Money
│   ├── 3_bear.md               # Agent-Sceptyk: 4-punktowy Forensic Check + czerwone flagi Smart Money
│   └── 4_judge.md              # Agent-Decydent: punktacja 1–10, pamięć historyczna, wysyłka Gmail
├── prompts/
│   └── committee_automation.md # Gotowy prompt do harmonogramu /automation
├── tests/
│   └── test_committee.py       # Testy jednostkowe (wykluczenia, Value/Growth, Forensic, Peers, History, Gmail)
└── raporty/
    └── RRRR-MM-DD.md           # Pełne archiwum debat komitetu
```

## Kluczowe moduły (v2)
1. **Smart Money (`enrichment.py`):** RKS KNF + skan ESPI art. 19 MAR dla GPW; transakcje insiderów SEC Form 4 (90d) i Short Interest (% float, days to cover) dla NYSE/Nasdaq.
2. **Peer Comparison & Rewizje EPS (`enrichment.py`):** Relatywna wycena (P/E, Fwd P/E, marża operacyjna) wobec mediany branży z całego skanowanego rynku + 2–3 najbliższych konkurentów oraz 30–60 dniowe rewizje EPS i konsensus ceny docelowej.
3. **Forensic Check („Wykrywacz kłamstw” w bilansie):** OCF vs Net Income, FCF Payout Ratio dla dywidendy, rozwodnienie akcji + Stock-Based Compensation (% OCF/przychodów) oraz dług krótkoterminowy (<12 mies.) vs gotówka i FCF.
4. **Kontekst Makro (`macro_context.py` + `agents/0_macro.md`):** US10Y / PL10Y, EUR/PLN, USD/PLN, ropa Brent, gaz, miedź, złoto, VIX i implikacje sektorowe.
5. **Pamięć historyczna (`history_manager.py` + `data/history.json`):** Automatyczne dopisywanie werdyktów z raportów i porównywanie zmian ceny/oceny przy kolejnych posiedzeniach komitetu.

## Szybki start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 1. Testy jednostkowe
.venv/bin/pytest -v

# 2. Kontekst makro (Agent 0)
.venv/bin/python macro_context.py

# 3. Skaner + wzbogacenie kandydatów (Agent 1)
.venv/bin/python screener.py

# 4. Zapis werdyktów z raportu do pamięci historycznej (data/history.json)
.venv/bin/python history_manager.py record-from-report raporty/2026-12-27.md

# 5. Wysyłka pełnego raportu przez wtyczkę Gmail (dodaj --dry-run dla podglądu)
.venv/bin/python send_gmail.py raporty/2026-12-27.md --dry-run
```

## Harmonogram `/automation` w Google Antigravity

Skopiuj treść z [`prompts/committee_automation.md`](prompts/committee_automation.md) i uruchom w Google Antigravity (`Pn–Pt 07:30 Europe/Warsaw`).
