# GPW + NYSE/Nasdaq Komitet Inwestycyjny (v5 — Regime-Aware Committee: Buy, Guard, Hold/Sell & Self-Learning)

Automatyczny system **7 agentów + silnik ilościowy** obejmujący cały cykl inwestycyjny na GPW i NYSE/Nasdaq:
- **Detektor Reżimu Rynkowego (Krok 0):** klasyfikacja `RISK_ON` / `NEUTRAL` / `RISK_OFF` osobno dla USA (`^GSPC`) i GPW (`ETFBW20TR.WA` + spot `WIG.WA`) na bazie SMA200, VIX i US10Y (`regime_detector.py` → `data/market_regime.json`)
- **Silnik Decyzyjny (EV / Asymetria / Kelly / Macierz Veto):** dynamiczne progi i wielkość pozycji dopasowane do aktywnego reżimu + twarda blokada `REGIME_BLOCK_GROWTH` dla spółek Growth w `RISK_OFF` (`decision_engine.py`)
- **Makro + Selekcja + Debata (Buy-Side):** `0_macro`, `1_screener`, `2_bull`, `3_bear` (Forensic Check), `4_judge`
- **Tarcza przed wynikami (Earnings Guard):** blokada zakupów `< 5` dni roboczych przed raportem kwartalnym + automatyczna kolejka na dzień po raporcie (`earnings_guard.py`)
- **Strażnik Tezy (Sell-Side Monitor):** monitoring posiadanych pozycji z `watchlist.json` i `paper_portfolio.json` pod kątem złamanej tezy (`thesis_monitor.py` + `6_sell_monitor.md`)
- **Wirtualny portfel + Miesięczne samouczenie:** rozliczanie Alphy 30/90/180d vs `WIG.WA` i `^GSPC` (`paper_portfolio.py` + `5_auditor.md` + `lessons_learned.md`)
- **Wysyłka HTML:** pełne raporty z nagłówkiem reżimu i alerty **`🚨 ZŁAMANA TEZA`** przez **wtyczkę Gmail** (`send_gmail.py`)

## Architektura projektu

```text
gpw-nyse-komitet/
├── .env.example                      # Opcjonalne nadpisania (GMAIL_TO, prefiks tematu)
├── watchlist.json                    # Portfel / obserwowani (obsługuje `thesis` + `invalidation_triggers`)
├── regime_detector.py                # Krok 0: detektor reżimu USA/GPW (SMA200, VIX, US10Y) -> data/market_regime.json
├── decision_engine.py                # Silnik decyzyjny: dynamiczne progi EV/Asymetrii, ułamkowy Kelly, Macierz Veto
├── macro_context.py                  # Agent 0: stopy, waluty, surowce, VIX -> data/macro_context.json
├── screener.py                       # Agent 1: skaner GPW + NYSE/Nasdaq + kolejka po wynikach
├── enrichment.py                     # Smart Money, Peers, Rewizje EPS, Forensic Check, Earnings Guard
├── earnings_guard.py                 # Tarcza przed wynikami (<5 dni roboczych) + data/post_earnings_queue.json
├── thesis_monitor.py                 # Strażnik Tezy (3Q spadek marż, skok długu, cięcie dywidendy, świeże raporty)
├── history_manager.py                # Pamięć historyczna wszystkich ocen (data/history.json)
├── paper_portfolio.py                # Wirtualny portfel (--add / --evaluate / --mark-audited)
├── send_gmail.py                     # Wysyłka raportów HTML przez wtyczkę Gmail (`gmail` CLI)
├── config/
│   ├── exclusions.json               # Twarde wykluczenia: Chiny/HK/VIE/ADR + wczesny biotech
│   └── universe_seed.json            # Uniwersum spółek GPW (WIG20/mWIG40/sWIG80) + USA
├── data/
│   ├── market_regime.json            # Aktualny reżim USA i GPW + dynamiczne parametry decyzyjne
│   ├── macro_context.json            # Dane makro dla Agenta 0
│   ├── thesis_monitor.json           # Diagnostyka Strażnika Tezy dla posiadanych pozycji
│   ├── candidates.json               # Wyjście Agenta 1 (max 3–5 wzbogaconych spółek lub [])
│   ├── post_earnings_queue.json      # Kolejka spółek wstrzymanych przed wynikami na dzień po raporcie
│   ├── screener_audit.json           # Audyt skanowania
│   ├── history.json                  # Pamięć historyczna wszystkich ocen komitetu
│   ├── paper_portfolio.json          # Wirtualny portfel rekomendacji >= 7.5/10 vs WIG.WA / ^GSPC
│   └── audit_due.json                # Pozycje gotowe do miesięcznego audytu (30/90/180 dni)
├── agents/
│   ├── 0_macro.md                    # Agent-Makro: 5-punktowy kontekst stóp/walut/surowców
│   ├── 1_screener.md                 # Agent-Screener: Value/Growth + filtry bonusowe + Earnings Guard
│   ├── 2_bull.md                     # Agent-Byk: teza KUP + Peers + Rewizje EPS + Smart Money
│   ├── 3_bear.md                     # Agent-Sceptyk: 4-punktowy Forensic Check + Smart Money
│   ├── 4_judge.md                    # Agent-Decydent: reżim + decision_engine + lessons_learned + Earnings Guard
│   ├── 5_auditor.md                  # Agent-Audytor: rozliczenia 30/90/180d, post-mortem, aktualizacja lekcji
│   ├── 6_sell_monitor.md             # Agent-Strażnik Tezy: monitoring wyjścia (ZŁAMANA TEZA)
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

## Najważniejsze komendy

```bash
# Testy jednostkowe
.venv/bin/pytest -v

# 0. Detektor Reżimu Rynkowego + Silnik Decyzyjny
.venv/bin/python regime_detector.py
.venv/bin/python decision_engine.py --ticker MU --market NASDAQ --type Growth \
  --bull-upside 45 --base-upside 22 --bear-downside -14

# 1. Strażnik Tezy (Sell-Side Monitor) — zapis własnej tezy na spółce z watchlist.json + skan
.venv/bin/python thesis_monitor.py --set-thesis NVDA \
  --thesis "Dominacja w infrastrukturze AI i marża brutto >70% przy wzroście przychodów >30% r/r." \
  --triggers "marża brutto <68%; spadek marży 3 kwartały z rzędu; nagły spadek zamówień hyperscalerów"
.venv/bin/python thesis_monitor.py

# 2. Tarcza przed wynikami (Earnings Guard)
.venv/bin/python earnings_guard.py --check NVDA
.venv/bin/python earnings_guard.py --due

# 3. Kontekst makro + Skaner + Wirtualny portfel
.venv/bin/python macro_context.py
.venv/bin/python screener.py
.venv/bin/python paper_portfolio.py --evaluate

# 4. Wysyłka raportu przez wtyczkę Gmail
.venv/bin/python send_gmail.py raporty/2026-12-27.md --dry-run
```

## Harmonogramy `/automation` w Google Antigravity

Skonfiguruj dwa zadania w zakładce **Automations**:
1. **Dzienny komitet + Reżim + Strażnik Tezy** (`CRON_TZ=Europe/Warsaw 30 7 * * 1-5`): [`prompts/committee_automation.md`](prompts/committee_automation.md)
2. **Miesięczny audyt i samouczenie** (`CRON_TZ=Europe/Warsaw 0 10 1 * *`): [`prompts/monthly_audit_automation.md`](prompts/monthly_audit_automation.md)
