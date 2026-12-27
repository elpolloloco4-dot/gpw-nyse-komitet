# GPW + NYSE/Nasdaq Komitet Inwestycyjny

Automatyczny system 4 agentów do wyszukiwania okazji inwestycyjnych (**Value / Dywidenda** oraz **Growth**) na GPW i NYSE/Nasdaq, zakończony debatą komitetu i wysyłką pełnego dziennego raportu HTML na **Gmail** (przez wtyczkę Gmail w Google Antigravity).

## Architektura projektu

```text
gpw-nyse-komitet/
├── .env.example                # Opcjonalne nadpisania (GMAIL_TO, prefiks tematu)
├── watchlist.json              # Twój portfel / obserwowane spółki (53 spółki GPW + USA)
├── screener.py                 # Agent 1: skaner GPW + NYSE/Nasdaq (Value + Growth)
├── send_gmail.py               # Wysyłka pełnego raportu HTML przez wtyczkę Gmail (`gmail` CLI)
├── config/
│   ├── exclusions.json         # Twarde wykluczenia: Chiny/HK/VIE/ADR + wczesny biotech
│   └── universe_seed.json      # Uniwersum spółek GPW (WIG20/mWIG40/sWIG80) + USA
├── data/
│   ├── candidates.json         # Wyjście Agenta 1 (max 3–5 spółek lub [])
│   └── screener_audit.json     # Audyt skanowania (wykluczenia i statystyki)
├── agents/
│   ├── 1_screener.md           # Reguły Selekcji (Value/Dywidenda + Growth)
│   ├── 2_bull.md               # Reguły Agenta-Byka (teza na KUP)
│   ├── 3_bear.md               # Reguły Agenta-Sceptyka (kontrola ryzyka)
│   └── 4_judge.md              # Reguły Agenta-Decydenta (punktacja 1–10, próg 7.5, wysyłka Gmail)
├── prompts/
│   └── committee_automation.md # Gotowy prompt do harmonogramu /automation
├── tests/
│   └── test_committee.py       # Testy jednostkowe
└── raporty/
    └── RRRR-MM-DD.md           # Pełne archiwum debat komitetu
```

## Szybki start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Wtyczka **Gmail** w Google Antigravity nie wymaga hasła aplikacji ani klucza API w `.env` — adres odbiorcy wykrywany jest automatycznie z podłączonego konta (`gmail readonly sendas --json`).

```bash
# 1. Uruchom testy jednostkowe
.venv/bin/pytest -q

# 2. Uruchom skaner (generuje data/candidates.json — max 5 kandydatów)
.venv/bin/python screener.py

# 3. Wyślij pełny raport dzienny przez wtyczkę Gmail (dodaj --dry-run dla podglądu bez wysyłki)
.venv/bin/python send_gmail.py raporty/2026-12-27.md --dry-run
```

## Harmonogram `/automation` w Google Antigravity

Skopiuj treść z [`prompts/committee_automation.md`](prompts/committee_automation.md) i uruchom w Google Antigravity (`Pn–Pt 07:30 Europe/Warsaw`).
Cały dzienny raport (z wyróżnionymi spółkami **≥ 7.5/10** w tabeli i temacie wiadomości) trafia bezpośrednio na Twój Gmail (w trybie bez nadzoru `AGY_UNATTENDED` skrypt automatycznie zapisuje szkic w Gmailu).
