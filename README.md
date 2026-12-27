# GPW + NYSE/Nasdaq Komitet Inwestycyjny

Automatyczny system 4 agentów do wyszukiwania okazji inwestycyjnych (**Value / Dywidenda** oraz **Growth**) na GPW i NYSE/Nasdaq, zakończony debatą komitetu i selektywną wysyłką alertów na WhatsApp (**CallMeBot**).

## Architektura projektu

```text
gpw-nyse-komitet/
├── .env                        # Twoje dane CallMeBot (nie commitować! wzór: .env.example)
├── .env.example                # Szablon konfiguracji CallMeBot
├── watchlist.json              # Twój portfel / obserwowane spółki (53 spółki GPW + USA)
├── screener.py                 # Agent 1: skaner GPW + NYSE/Nasdaq (Value + Growth)
├── send_whatsapp.py            # Wysyłka alertów na WhatsApp (CallMeBot + --dry-run)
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
│   └── 4_judge.md              # Reguły Agenta-Decydenta (punktacja 1–10, próg 7.5)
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
cp .env.example .env
```

Uzupełnij `.env` danymi z CallMeBot (`CALLMEBOT_PHONE`, `CALLMEBOT_APIKEY`), a następnie przetestuj:

```bash
# 1. Uruchom testy jednostkowe
.venv/bin/pytest -q

# 2. Uruchom skaner (generuje data/candidates.json — max 5 kandydatów)
.venv/bin/python screener.py

# 3. Przetestuj wysyłkę WhatsApp bez faktycznego wysyłania
.venv/bin/python send_whatsapp.py --text "Test komitetu GPW+NYSE" --dry-run
```

## Harmonogram `/automation` w Google Antigravity

Skopiuj treść z [`prompts/committee_automation.md`](prompts/committee_automation.md) i uruchom w Google Antigravity (`Pn–Pt 07:30 Europe/Warsaw`).
Alerty na WhatsApp wysyłane są **wyłącznie** dla spółek z oceną **≥ 7.5/10** od Agenta-Decydenta.
