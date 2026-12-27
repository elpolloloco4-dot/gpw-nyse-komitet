# GPW + NYSE/Nasdaq Komitet Inwestycyjny (v3 — 6 Agentów + Paper Portfolio)

Automatyczny system **6 agentów** do wyszukiwania okazji inwestycyjnych (**Value / Dywidenda** oraz **Growth**) na GPW i NYSE/Nasdaq — z kontekstem makro, sygnałami Smart Money, porównaniem z branżą, rewizjami EPS, audytem bilansu (*Forensic Check*), pamięcią historyczną, **wirtualnym portfelem (paper trading)**, **miesięczną pętlą samouczenia (`Agent-Audytor` + `lessons_learned.md`)** oraz wysyłką pełnych raportów HTML przez **wtyczkę Gmail**.

## Architektura projektu

```text
gpw-nyse-komitet/
├── .env.example                      # Opcjonalne nadpisania (GMAIL_TO, prefiks tematu)
├── watchlist.json                    # Twój portfel / obserwowane spółki (53 spółki GPW + USA)
├── macro_context.py                  # Agent 0: stopy, waluty, surowce, VIX -> data/macro_context.json
├── screener.py                       # Agent 1: skaner GPW + NYSE/Nasdaq (Value + Growth + bonusy)
├── enrichment.py                     # Wzbogacanie: Smart Money, Peers, Rewizje EPS, Forensic Check
├── history_manager.py                # Pamięć historyczna wszystkich ocen (data/history.json)
├── paper_portfolio.py                # Wirtualny portfel (--add / --evaluate / --mark-audited)
├── send_gmail.py                     # Wysyłka raportów dziennych i miesięcznych przez wtyczkę Gmail
├── config/
│   ├── exclusions.json               # Twarde wykluczenia: Chiny/HK/VIE/ADR + wczesny biotech
│   └── universe_seed.json            # Uniwersum spółek GPW (WIG20/mWIG40/sWIG80) + USA
├── data/
│   ├── macro_context.json            # Dane makro dla Agenta 0
│   ├── candidates.json               # Wyjście Agenta 1 (max 3–5 wzbogaconych spółek lub [])
│   ├── screener_audit.json           # Audyt skanowania
│   ├── history.json                  # Pamięć historyczna wszystkich ocen komitetu
│   ├── paper_portfolio.json          # Wirtualny portfel rekomendacji >= 7.5/10 vs WIG.WA / ^GSPC
│   └── audit_due.json                # Pozycje gotowe do audytu (progi 30/90/180 dni)
├── agents/
│   ├── 0_macro.md                    # Agent-Makro: 5-punktowy kontekst stóp/walut/surowców
│   ├── 1_screener.md                 # Agent-Screener: Value/Growth + filtry bonusowe
│   ├── 2_bull.md                     # Agent-Byk: teza KUP + Peers + Rewizje EPS + Smart Money
│   ├── 3_bear.md                     # Agent-Sceptyk: 4-punktowy Forensic Check + Smart Money
│   ├── 4_judge.md                    # Agent-Decydent: lessons_learned.md + punktacja + paper_portfolio --add
│   ├── 5_auditor.md                  # Agent-Audytor: rozliczenia 30/90/180d, post-mortem, aktualizacja lekcji
│   └── lessons_learned.md            # Pamięć samouczenia (max 15 aktywnych reguł)
├── prompts/
│   ├── committee_automation.md       # Harmonogram dzienny (Pn–Pt 07:30 Europe/Warsaw)
│   └── monthly_audit_automation.md   # Harmonogram miesięczny (1. dnia miesiąca 10:00 Europe/Warsaw)
├── tests/
│   └── test_committee.py             # Testy jednostkowe
└── raporty/
    ├── RRRR-MM-DD.md                 # Archiwum debat dziennych
    └── audyt-RRRR-MM.md              # Miesięczne raporty skuteczności i Alphy
```

## Szybki start i komendy

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 1. Testy jednostkowe
.venv/bin/pytest -v

# 2. Kontekst makro (Agent 0) + Skaner (Agent 1)
.venv/bin/python macro_context.py
.venv/bin/python screener.py

# 3. Wirtualny portfel (paper trading vs WIG.WA / ^GSPC)
.venv/bin/python paper_portfolio.py --add "MU" "NASDAQ" "Growth" 7.8 "Skrót tezy" "Główne ryzyko"
.venv/bin/python paper_portfolio.py --evaluate
.venv/bin/python paper_portfolio.py --mark-audited "2026-12-27_MU" 30d

# 4. Pamięć historyczna i wysyłka raportu przez wtyczkę Gmail
.venv/bin/python history_manager.py record-from-report raporty/2026-12-27.md
.venv/bin/python send_gmail.py raporty/2026-12-27.md --dry-run
```

## Harmonogramy `/automation` w Google Antigravity

Skonfiguruj dwa zadania w zakładce **Automations**:
1. **Dzienny komitet** (`CRON_TZ=Europe/Warsaw 30 7 * * 1-5`): [`prompts/committee_automation.md`](prompts/committee_automation.md)
2. **Miesięczny audyt i samouczenie** (`CRON_TZ=Europe/Warsaw 0 10 1 * *`): [`prompts/monthly_audit_automation.md`](prompts/monthly_audit_automation.md)
