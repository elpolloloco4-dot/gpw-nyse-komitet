# GPW + NYSE/Nasdaq Komitet Inwestycyjny (v6 — SQLite WAL, Stooq Data Layer, Pydantic v2 Fact-Checker & Dead Man's Switch)

Produkcyjny system **7 agentów + silnik ilościowy + warstwa niezawodności** dla rynków GPW oraz NYSE/Nasdaq:
- **Jedna baza stanu SQLite (`db.py` + `data/komitet.db`, tryb WAL):** 8 tabel (`market_regimes`, `candidates`, `post_earnings_queue`, `decisions_history`, `paper_portfolio`, `thesis_reviews`, `price_cache`, `system_runs`) + czytelny CLI `db.py --dump-today`. `watchlist.json` pozostaje ręcznie edytowalnym plikiem konfiguracyjnym.
- **Scenralizowana warstwa danych (`data_provider.py`):** jednolity interfejs (`get_ohlcv`, `get_latest_price`, `get_fundamentals`, `get_macro`); dla GPW najpierw CSV **Stooq** (`MUR.WA` → `mur`, `WIG.WA` → `wig`) z automatycznym fallbackiem do `yfinance`, dla NYSE/makro `yfinance`, oraz dzienny cache w `price_cache` (`--no-cache` wymusza odświeżenie).
- **Walidator Pydantic v2 + Fact-Checker (`schemas.py` + `decision_engine.py`):** ścisłe modele `VetoChecks`, `Scenario`, `JudgeInput`, `DecisionOutput` (suma prawdopodobieństw = `1.0`, `bear < 0`, `bull > base > bear`, spójność waluty `PLN`/`USD`). Jeśli waluta jest błędna albo `reported_price` odbiega o `> 5%` od rynku, `decision_engine.py` przerywa z **kodem wyjścia `2`** i wymusza korektę w `agents/4_judge.md`.
- **Detektor Reżimu Rynkowego (`regime_detector.py`):** `RISK_ON` / `NEUTRAL` / `RISK_OFF` osobno dla USA i GPW z dynamicznymi progami EV/Asymetrii/Kelly'ego i twardą blokadą `REGIME_BLOCK_GROWTH` w `RISK_OFF`.
- **Tarcza przed wynikami (`earnings_guard.py`) + Strażnik Tezy (`thesis_monitor.py`) + Paper Portfolio (`paper_portfolio.py` + `5_auditor.md`)**.
- **Monitoring awarii i Dead Man's Switch (`monitor.py`):** wrapper `--run` i dekorator `@track_run` logujące przebiegi w `system_runs`, natychmiastowy alert Gmail **`[BŁĄD SYSTEMU] <skrypt>`** (nazwa błędu + ostatnie 5 linii tracebacku) oraz piątkowy raport zdrowia `--health-report` (max 5 linijek).

## Architektura projektu

```text
gpw-nyse-komitet/
├── watchlist.json                    # Ręcznie edytowalny portfel / obserwowani (z polami thesis/triggers)
├── db.py                             # Warstwa SQLite WAL (`data/komitet.db`) + CLI `--dump-today` / `--checkpoint`
├── migrate_json_to_sqlite.py         # Jednorazowa migracja starych data/*.json -> komitet.db + backup w archive_json/
├── data_provider.py                  # Jednolita warstwa danych: Stooq (GPW) + yfinance + dzienny SQLite price_cache
├── schemas.py                        # Modele Pydantic v2: VetoChecks, Scenario, JudgeInput, DecisionOutput
├── monitor.py                        # Wrapper `--run`, dekorator `@track_run`, alerty `[BŁĄD SYSTEMU]`, `--health-report`
├── regime_detector.py                # Krok 0: detektor reżimu USA/GPW (SMA200, VIX, US10Y) -> `market_regimes`
├── decision_engine.py                # Silnik decyzyjny: Fact-Checker (exit 2), dynamiczne progi EV/Kelly, Macierz Veto
├── macro_context.py                  # Agent 0: stopy, waluty, surowce, VIX -> `price_cache:macro_snapshot`
├── screener.py                       # Agent 1: skaner GPW + NYSE/Nasdaq + kolejka po wynikach -> `candidates`
├── enrichment.py                     # Smart Money, Peers, Rewizje EPS, Forensic Check, Earnings Guard
├── earnings_guard.py                 # Tarcza przed wynikami (<5 dni roboczych) -> `post_earnings_queue`
├── thesis_monitor.py                 # Strażnik Tezy (3Q spadek marż, skok długu, cięcie dywidendy) -> `thesis_reviews`
├── history_manager.py                # Pamięć historyczna ocen -> `decisions_history`
├── paper_portfolio.py                # Wirtualny portfel 30/90/180d -> `paper_portfolio`
├── send_gmail.py                     # Raporty HTML i alerty awarii/zdrowia przez wtyczkę Gmail (`gmail` CLI)
├── data/
│   ├── komitet.db                    # Jedyna baza stanu SQLite (WAL)
│   └── archive_json/                 # Kopia zapasowa zmigrowanych plików JSON
├── agents/                           # 7 plików ról + lessons_learned.md (max 15 aktywnych zasad)
├── prompts/
│   ├── committee_automation.md       # Pn–Pt 07:30 Europe/Warsaw
│   ├── monthly_audit_automation.md   # 1. dnia miesiąca 10:00 Europe/Warsaw
│   └── weekly_health_automation.md   # Piątek 18:00 Europe/Warsaw (Dead Man's Switch)
├── tests/
│   ├── test_core.py                  # Testy v6: SQLite/migracja, Stooq+cache, Pydantic+Fact-Checker, monitor+alerty
│   └── test_committee.py             # Testy domenowe komitetu
└── raporty/                          # Pełne archiwum debat dziennych i audytów miesięcznych
```

## Najważniejsze komendy

```bash
# Testy jednostkowe (cały zestaw)
.venv/bin/pytest -v

# Podgląd stanu z SQLite dla agentów (i checkpoint przed commitem)
.venv/bin/python db.py --dump-today
.venv/bin/python db.py --stats
.venv/bin/python db.py --checkpoint

# Uruchamianie skryptów pod nadzorem monitor.py (log do system_runs + alert na Gmail przy błędzie)
.venv/bin/python monitor.py --run regime_detector.py
.venv/bin/python monitor.py --run screener.py -- --no-cache
.venv/bin/python monitor.py --run thesis_monitor.py

# Silnik decyzyjny z walidacją Pydantic v2 i Fact-Checkerem (kod wyjścia 2 przy halucynacji ceny/waluty)
.venv/bin/python decision_engine.py --ticker MU --market NASDAQ --type Growth \
  --currency USD --reported-price 760.19 --bull-upside 45 --base-upside 22 --bear-downside -14

# Tygodniowy Dead Man's Switch (piątek 18:00)
.venv/bin/python monitor.py --health-report --dry-run
```

## Harmonogramy `/automation` w Google Antigravity

Skonfiguruj trzy zadania w zakładce **Automations**:
1. **Dzienny komitet + Reżim + Strażnik Tezy** (`CRON_TZ=Europe/Warsaw 30 7 * * 1-5`): [`prompts/committee_automation.md`](prompts/committee_automation.md)
2. **Miesięczny audyt i samouczenie** (`CRON_TZ=Europe/Warsaw 0 10 1 * *`): [`prompts/monthly_audit_automation.md`](prompts/monthly_audit_automation.md)
3. **Tygodniowy raport zdrowia (Dead Man's Switch)** (`CRON_TZ=Europe/Warsaw 0 18 * * 5`): [`prompts/weekly_health_automation.md`](prompts/weekly_health_automation.md)
