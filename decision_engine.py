#!/usr/bin/env python3
"""Quantitative Decision Engine with Pydantic v2 Validation, Fact-Checker & SQLite Persistence.

Flow:
  1. Validates Judge input with `schemas.JudgeInput` (Pydantic v2):
     - sum of probabilities == 1.0 (tol 0.001)
     - bear.return_pct < 0 and bull > base > bear
     - required currency (PLN for GPW, USD for NYSE/NASDAQ) & reported_price > 0
  2. Fact-Checker (anti-hallucination guard):
     - Cross-checks `currency` and `reported_price` against raw SQLite `candidates`
       or `data_provider.get_latest_price(ticker)`.
     - If currency mismatches OR price deviates by > 5.0% from market -> exits with
       **exit code 2** and actionable error message (so Agent-Decydent corrects inputs).
  3. Loads active market regime from SQLite `market_regimes` (or `--regime-file` /
     `--override-regime`) and applies dynamic thresholds:
     - RISK_ON:  EV >= 12.0%, Asymmetry >= 1.8, Kelly 0.25x (cap 5.0%), Value + Growth
     - NEUTRAL:  EV >= 15.0%, Asymmetry >= 2.0, Kelly 0.20x (cap 3.5%), Value + Growth
     - RISK_OFF: EV >= 20.0%, Asymmetry >= 2.5, Kelly 0.15x (cap 2.5%), Value ONLY
                 (Growth stocks are hard-rejected with `REGIME_BLOCK_GROWTH`).
  4. Saves validated `DecisionOutput` into SQLite `decisions_history` (unless `--dry-run`).

CLI usage:
    python decision_engine.py --input-json judge_input.json
    python decision_engine.py --ticker MU --market NASDAQ --type Growth \\
        --currency USD --reported-price 760.19 \\
        --bull-upside 45 --base-upside 22 --bear-downside -14
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

import data_provider
import db
import regime_detector
from schemas import (
    AppliedThresholds,
    DecisionMetrics,
    DecisionOutput,
    FactCheckResult,
    JudgeInput,
    Scenario,
    SizingResult,
    VetoChecks,
)

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
MAX_PRICE_DEVIATION_PCT = 5.0
VALIDATION_EXIT_CODE = 2


class FactCheckError(ValueError):
    """Raised when JudgeInput fails Pydantic validation or market price/currency fact-checking."""


def normalize_market_bucket(market: str, ticker: str = "") -> str:
    m = (market or "").strip().upper()
    t = (ticker or "").strip().upper()
    if m in {"GPW", "WSE", "XWAR"} or t.endswith(".WA"):
        return "GPW"
    return "USA"


def normalize_stock_type(stock_type: str) -> str:
    s = (stock_type or "").strip().lower()
    if "value" in s or "dywid" in s or "dividend" in s:
        return "Value"
    if "growth" in s or "wzrost" in s:
        return "Growth"
    raise FactCheckError(f"Nieznany typ spółki: {stock_type!r}. Oczekiwano 'Value' lub 'Growth'.")


def load_regime_context(
    regime_file: Path | None = None,
    override_regime: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load market regime from override, explicit JSON file, or SQLite `market_regimes`."""
    if override_regime:
        reg = override_regime.strip().upper()
        params = regime_detector.get_decision_params(reg)
        return {
            "date": db.today_warsaw_str(),
            "regime_us": reg,
            "regime_gpw": reg,
            "global_regime": reg,
            "report_header": f"Reżim GPW: {reg} | Reżim USA: {reg} (symulacja)",
            "decision_params": {"USA": dict(params), "GPW": dict(params)},
            "source": "override",
        }

    if regime_file is not None:
        if not regime_file.exists():
            raise FileNotFoundError(f"Brak pliku reżimu rynkowego: {regime_file}")
        data = json.loads(regime_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or ("regime_us" not in data and "regime_gpw" not in data):
            raise ValueError(f"Nieprawidłowy format pliku reżimu: {regime_file}")
        return data

    reg_db = db.get_latest_market_regime(db_path=db_path)
    if reg_db is not None:
        return reg_db

    raise FileNotFoundError(
        "Brak rekordu reżimu rynkowego w bazie SQLite (`market_regimes`). "
        "Uruchom najpierw `.venv/bin/python regime_detector.py`."
    )


def resolve_regime_for_market(regime_data: dict[str, Any], market_bucket: str) -> tuple[str, dict[str, Any]]:
    key = "regime_gpw" if market_bucket == "GPW" else "regime_us"
    active_regime = str(regime_data.get(key) or regime_data.get("global_regime") or "NEUTRAL").strip().upper()
    canonical = regime_detector.get_decision_params(active_regime)
    json_params = (regime_data.get("decision_params") or {}).get(market_bucket)
    merged = {**canonical, **json_params} if isinstance(json_params, dict) else canonical
    return active_regime, merged


def run_fact_checker(
    judge_input: JudgeInput,
    db_path: Path | str | None = None,
    use_cache: bool = True,
    max_deviation_pct: float = MAX_PRICE_DEVIATION_PCT,
) -> tuple[FactCheckResult, bool]:
    """Cross-check Judge's currency and reported_price against SQLite `candidates` / `data_provider`.

    Returns `(FactCheckResult, db_earnings_guard_triggered)`.
    Raises `FactCheckError` if currency mismatches or price deviates by > `max_deviation_pct`.
    """
    cand = db.get_candidate_by_ticker(judge_input.ticker, db_path=db_path)
    db_eg_triggered = False

    if cand is not None and cand.get("price"):
        ref_price = float(cand["price"])
        ref_currency = str(cand.get("currency") or data_provider.infer_currency(judge_input.ticker, judge_input.market)).upper()
        ref_source = f"sqlite:candidates ({cand.get('_run_date', 'latest')})"
        db_eg_triggered = bool((cand.get("earnings_guard") or {}).get("guard_triggered", False))
    else:
        latest = data_provider.get_latest_price(judge_input.ticker, use_cache=use_cache, db_path=db_path)
        if not latest or latest.get("price") is None or float(latest["price"]) <= 0:
            raise FactCheckError(
                f"FACT-CHECK BŁĄD: Nie udało się zweryfikować ceny rynkowej dla {judge_input.ticker} "
                f"ani w tabeli `candidates`, ani przez `data_provider.py`."
            )
        ref_price = float(latest["price"])
        ref_currency = str(latest.get("currency") or data_provider.infer_currency(judge_input.ticker, judge_input.market)).upper()
        ref_source = f"data_provider:{latest.get('source', 'unknown')} ({latest.get('date', 'today')})"

    if judge_input.currency != ref_currency:
        raise FactCheckError(
            f"FACT-CHECK BŁĄD WALUTY dla {judge_input.ticker}: Decydent podał '{judge_input.currency}', "
            f"a źródło rynkowe ({ref_source}) wskazuje '{ref_currency}'."
        )

    dev_pct = abs(judge_input.reported_price - ref_price) / ref_price * 100.0
    if dev_pct > max_deviation_pct:
        raise FactCheckError(
            f"FACT-CHECK BŁĄD CENY dla {judge_input.ticker}: Decydent podał {judge_input.reported_price:.2f} {judge_input.currency}, "
            f"podczas gdy cena rynkowa ({ref_source}) wynosi {ref_price:.2f} {ref_currency} "
            f"(odchylenie {dev_pct:.2f}% > dopuszczalne {max_deviation_pct:.1f}%). "
            f"Sprawdź surowe dane komendą `.venv/bin/python db.py --dump-today --section candidates` i popraw wejście."
        )

    return (
        FactCheckResult(
            passed=True,
            source=ref_source,
            expected_currency=ref_currency,
            reported_currency=judge_input.currency,
            market_price=round(ref_price, 4),
            reported_price=round(judge_input.reported_price, 4),
            price_deviation_pct=round(dev_pct, 2),
            max_allowed_deviation_pct=max_deviation_pct,
            detail=f"OK ({judge_input.reported_price:.2f} vs {ref_price:.2f} {ref_currency}, odchylenie {dev_pct:.2f}% <= {max_deviation_pct:.1f}%).",
        ),
        db_eg_triggered,
    )


def compute_scenario_metrics(
    bull_upside_pct: float,
    base_upside_pct: float,
    bear_downside_pct: float,
    p_bull: float = 0.25,
    p_base: float = 0.50,
    p_bear: float = 0.25,
) -> dict[str, float]:
    """Compute Expected Value (%), Upside/Downside Asymmetry, and Full Kelly (%)."""
    bear_ret = -abs(float(bear_downside_pct))
    bull_ret = float(bull_upside_pct)
    base_ret = float(base_upside_pct)

    ev_pct = (p_bull * bull_ret) + (p_base * base_ret) + (p_bear * bear_ret)

    p_win = p_bull + p_base
    weighted_upside_pct = ((p_bull * bull_ret) + (p_base * base_ret)) / p_win if p_win > 0 else 0.0
    downside_abs = abs(bear_ret)

    asymmetry = (weighted_upside_pct / downside_abs) if downside_abs > 0 else 0.0
    full_kelly_frac = max(0.0, (p_win * asymmetry - p_bear) / asymmetry) if (asymmetry > 0 and p_win > 0) else 0.0

    return {
        "ev_pct": round(ev_pct, 2),
        "weighted_upside_pct": round(weighted_upside_pct, 2),
        "bear_downside_pct": round(bear_ret, 2),
        "asymmetry": round(asymmetry, 2),
        "p_win": round(p_win, 3),
        "p_loss": round(p_bear, 3),
        "full_kelly_pct": round(full_kelly_frac * 100.0, 2),
    }


def evaluate_judge_input(
    judge_input: JudgeInput,
    regime_data: dict[str, Any] | None = None,
    regime_file: Path | None = None,
    override_regime: str | None = None,
    db_path: Path | str | None = None,
    use_cache: bool = True,
    skip_fact_check: bool = False,
    persist_to_db: bool = True,
) -> DecisionOutput:
    """Validate via Fact-Checker, apply dynamic regime rules, and persist DecisionOutput to SQLite."""
    market_bucket = normalize_market_bucket(judge_input.market, judge_input.ticker)

    # 1. Fact-Checker BEFORE EV & Kelly
    if skip_fact_check:
        fact_res = FactCheckResult(
            passed=True,
            source="skipped_by_caller",
            expected_currency=judge_input.currency,
            reported_currency=judge_input.currency,
            market_price=judge_input.reported_price,
            reported_price=judge_input.reported_price,
            price_deviation_pct=0.0,
            detail="Fact-check pominięty jawnie przez wywołującego.",
        )
        db_eg_triggered = False
    else:
        fact_res, db_eg_triggered = run_fact_checker(
            judge_input=judge_input,
            db_path=db_path,
            use_cache=use_cache,
        )

    # 2. Load market regime
    reg_ctx = (
        regime_data
        if regime_data is not None
        else load_regime_context(regime_file=regime_file, override_regime=override_regime, db_path=db_path)
    )
    active_regime, thresholds = resolve_regime_for_market(reg_ctx, market_bucket)

    # 3. Compute scenario metrics
    m = compute_scenario_metrics(
        bull_upside_pct=judge_input.bull.return_pct,
        base_upside_pct=judge_input.base.return_pct,
        bear_downside_pct=judge_input.bear.return_pct,
        p_bull=judge_input.bull.probability,
        p_base=judge_input.base.probability,
        p_bear=judge_input.bear.probability,
    )

    min_ev = float(thresholds["min_ev_pct"])
    min_asym = float(thresholds["min_asymmetry"])
    kelly_mult = float(thresholds["kelly_multiplier"])
    max_cap = float(thresholds["max_position_pct"])
    allowed_types = list(thresholds["allowed_types"])
    block_growth = bool(thresholds.get("block_growth", False))

    ev_pass = m["ev_pct"] >= min_ev
    asym_pass = m["asymmetry"] >= min_asym

    raw_fractional_kelly_pct = round(m["full_kelly_pct"] * kelly_mult, 2)
    capped_kelly_pct = round(min(max_cap, raw_fractional_kelly_pct), 2)

    eg_triggered = bool(judge_input.earnings_guard_triggered or db_eg_triggered or not judge_input.veto_checks.earnings_guard_clear)
    veto_flags = judge_input.veto_checks.failed_flags()
    veto_passed = len(veto_flags) == 0

    reasons: list[str] = []
    if block_growth and judge_input.stock_type == "Growth":
        status = "REGIME_BLOCK_GROWTH"
        rec_pos = 0.0
        reasons.append(
            f"Twardy filtr reżimu {active_regime}: spółki Growth są zablokowane (dozwolone wyłącznie Value z zaliczoną Macierzą Veto)."
        )
    elif eg_triggered:
        status = "HOLD_BEFORE_EARNINGS"
        rec_pos = 0.0
        reasons.append("Aktywna Tarcza przed wynikami (< 5 dni roboczych do raportu kwartalnego) — odłóż do kolejki po wynikach.")
    elif not veto_passed:
        status = "VETO_REJECTED"
        rec_pos = 0.0
        reasons.append(f"Odrzucono przez Macierz Veto: {'; '.join(veto_flags)}.")
    elif not (ev_pass and asym_pass):
        status = "REJECTED_THRESHOLDS"
        rec_pos = 0.0
        if not ev_pass:
            reasons.append(f"EV {m['ev_pct']:.2f}% poniżej progu {min_ev:.1f}% dla reżimu {active_regime}.")
        if not asym_pass:
            reasons.append(f"Asymetria {m['asymmetry']:.2f} poniżej progu {min_asym:.1f} dla reżimu {active_regime}.")
    else:
        status = "APPROVED"
        rec_pos = capped_kelly_pct
        reasons.append(
            f"Spółka spełnia wszystkie progi dla {active_regime} (EV {m['ev_pct']:.2f}% >= {min_ev:.1f}%, "
            f"Asymetria {m['asymmetry']:.2f} >= {min_asym:.1f}) i przechodzi Macierz Veto."
        )

    output = DecisionOutput(
        evaluated_at_warsaw=datetime.now(timezone.utc).astimezone(WARSAW_TZ).strftime("%Y-%m-%d %H:%M %Z"),
        ticker=judge_input.ticker,
        market=judge_input.market,
        regime_market_bucket=market_bucket,  # type: ignore[arg-type]
        stock_type=judge_input.stock_type,
        currency=judge_input.currency,
        reported_price=round(judge_input.reported_price, 4),
        active_regime=active_regime,  # type: ignore[arg-type]
        regime_date=reg_ctx.get("date"),
        regime_report_header=reg_ctx.get("report_header"),
        applied_thresholds=AppliedThresholds(
            min_ev_pct=min_ev,
            min_asymmetry=min_asym,
            kelly_multiplier=kelly_mult,
            max_position_pct=max_cap,
            allowed_types=allowed_types,
            block_growth=block_growth,
        ),
        fact_check=fact_res,
        scenarios={
            "bull_upside_pct": float(judge_input.bull.return_pct),
            "base_upside_pct": float(judge_input.base.return_pct),
            "bear_downside_pct": m["bear_downside_pct"],
            "p_bull": float(judge_input.bull.probability),
            "p_base": float(judge_input.base.probability),
            "p_bear": float(judge_input.bear.probability),
        },
        metrics=DecisionMetrics(**m),
        checks={
            "type_allowed_in_regime": not (block_growth and judge_input.stock_type == "Growth"),
            "ev_pass": ev_pass,
            "asymmetry_pass": asym_pass,
            "earnings_guard_clear": not eg_triggered,
            "veto_matrix_passed": veto_passed,
            "fact_check_passed": fact_res.passed,
        },
        veto_matrix={"passed": veto_passed, "flags": veto_flags},
        sizing=SizingResult(
            full_kelly_pct=m["full_kelly_pct"],
            kelly_multiplier=kelly_mult,
            fractional_kelly_raw_pct=raw_fractional_kelly_pct,
            max_position_cap_pct=max_cap,
            recommended_position_pct=rec_pos,
        ),
        status=status,  # type: ignore[arg-type]
        reasons=reasons,
    )

    if persist_to_db:
        db.upsert_decision(
            {
                "date": db.today_warsaw_str(),
                "ticker": output.ticker,
                "market": output.market,
                "path": output.stock_type,
                "currency": output.currency,
                "price": output.reported_price,
                "committee_score": judge_input.committee_score,
                "active_regime": output.active_regime,
                "ev_pct": output.metrics.ev_pct,
                "asymmetry": output.metrics.asymmetry,
                "full_kelly_pct": output.sizing.full_kelly_pct,
                "recommended_position_pct": output.sizing.recommended_position_pct,
                "veto_passed": veto_passed,
                "veto_flags": veto_flags,
                "verdict": output.status,
                "reason": " ".join(output.reasons),
                "payload": output.model_dump(),
            },
            db_path=db_path,
        )

    return output


def evaluate_decision(
    ticker: str,
    market: str,
    stock_type: str,
    bull_upside_pct: float,
    base_upside_pct: float,
    bear_downside_pct: float,
    p_bull: float = 0.25,
    p_base: float = 0.50,
    p_bear: float = 0.25,
    currency: str | None = None,
    reported_price: float | None = None,
    regime_data: dict[str, Any] | None = None,
    regime_file: Path | None = None,
    override_regime: str | None = None,
    veto_flags: list[str] | None = None,
    earnings_guard_triggered: bool = False,
    db_path: Path | str | None = None,
    use_cache: bool = True,
    skip_fact_check: bool = False,
    persist_to_db: bool = True,
) -> dict[str, Any]:
    """Convenience wrapper building `JudgeInput` and returning `DecisionOutput.model_dump()`."""
    norm_type = normalize_stock_type(stock_type)
    mkt_up = market.strip().upper()
    if mkt_up not in {"GPW", "NYSE", "NASDAQ", "USA"}:
        mkt_up = "GPW" if ticker.strip().upper().endswith(".WA") else "USA"

    inferred_curr = (currency or data_provider.infer_currency(ticker, mkt_up)).strip().upper()
    price_val = reported_price
    if price_val is None and skip_fact_check:
        price_val = 100.0
    elif price_val is None:
        # Try pulling from SQLite candidates or data_provider only if caller omitted it
        cand = db.get_candidate_by_ticker(ticker, db_path=db_path)
        if cand and cand.get("price"):
            price_val = float(cand["price"])
        else:
            latest = data_provider.get_latest_price(ticker, use_cache=use_cache, db_path=db_path)
            price_val = float(latest["price"]) if latest and latest.get("price") else 0.0

    try:
        j_in = JudgeInput(
            ticker=ticker,
            market=mkt_up,  # type: ignore[arg-type]
            stock_type=norm_type,  # type: ignore[arg-type]
            currency=inferred_curr,  # type: ignore[arg-type]
            reported_price=float(price_val),
            bull=Scenario(return_pct=float(bull_upside_pct), probability=float(p_bull)),
            base=Scenario(return_pct=float(base_upside_pct), probability=float(p_base)),
            bear=Scenario(return_pct=float(bear_downside_pct), probability=float(p_bear)),
            veto_checks=VetoChecks(flags=list(veto_flags or [])),
            earnings_guard_triggered=earnings_guard_triggered,
        )
    except ValidationError as exc:
        raise FactCheckError(f"Błąd walidacji Pydantic (JudgeInput):\n{exc}") from exc

    out = evaluate_judge_input(
        judge_input=j_in,
        regime_data=regime_data,
        regime_file=regime_file,
        override_regime=override_regime,
        db_path=db_path,
        use_cache=use_cache,
        skip_fact_check=skip_fact_check,
        persist_to_db=persist_to_db,
    )
    return out.model_dump()


def format_stdout_summary(res: dict[str, Any]) -> str:
    th = res["applied_thresholds"]
    m = res["metrics"]
    sz = res["sizing"]
    fc = res["fact_check"]
    lines = [
        f"=== DECISION ENGINE: {res['ticker']} ({res['market']} | {res['stock_type']} | {res['reported_price']} {res['currency']}) ===",
        f"Aktywny reżim ({res['regime_market_bucket']}): {res['active_regime']}"
        + (f" [{res['regime_report_header']}]" if res.get("regime_report_header") else ""),
        f"Fact-Check: {fc['detail']} [źródło: {fc['source']}]",
        (
            f"Zastosowane progi: EV >= {th['min_ev_pct']:.1f}% | Asymetria >= {th['min_asymmetry']:.1f} | "
            f"Kelly {th['kelly_multiplier']}x (cap {th['max_position_pct']:.1f}%) | "
            f"Dozwolone typy: {', '.join(th['allowed_types'])}"
        ),
        (
            f"Wyniki ilościowe: EV = {m['ev_pct']:+.2f}% | Asymetria = {m['asymmetry']:.2f} "
            f"(Upside {m['weighted_upside_pct']:+.2f}% / Bear {m['bear_downside_pct']:.2f}%) | "
            f"Pełny Kelly = {sz['full_kelly_pct']:.2f}%"
        ),
        (
            f"Macierz Veto: {'PASS' if res['veto_matrix']['passed'] else 'FAIL (' + '; '.join(res['veto_matrix']['flags']) + ')'} | "
            f"Earnings Guard: {'CLEAR' if res['checks']['earnings_guard_clear'] else 'HOLD (<5d)'}"
        ),
        f"WERDYKT: {res['status']} | Rekomendowana pozycja: {sz['recommended_position_pct']:.2f}% portfela",
        f"Uzasadnienie: {' '.join(res['reasons'])}",
    ]
    return "\n".join(lines)


def _load_judge_input_json(raw_arg: str) -> JudgeInput:
    p = Path(raw_arg)
    raw_text = p.read_text(encoding="utf-8") if p.exists() and p.is_file() else raw_arg
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise FactCheckError(f"Nieprawidłowy JSON wejściowy: {exc}") from exc
    try:
        return JudgeInput.model_validate(data)
    except ValidationError as exc:
        raise FactCheckError(f"Błąd walidacji Pydantic (JudgeInput):\n{exc}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Dynamic Decision Engine (Pydantic v2 + Fact-Checker + Regime Thresholds + SQLite)."
    )
    parser.add_argument("--input-json", help="Ścieżka do pliku JSON lub surowy JSON zgodny ze schemas.JudgeInput.")
    parser.add_argument("--ticker", help="Ticker spółki (np. MU, ALR.WA).")
    parser.add_argument("--market", help="Rynek: GPW, NYSE, NASDAQ lub USA.")
    parser.add_argument("--type", dest="stock_type", help="Typ okazji: Value lub Growth.")
    parser.add_argument("--currency", help="Waluta raportowana przez Decydenta: PLN lub USD.")
    parser.add_argument("--reported-price", type=float, help="Cena rynkowa raportowana przez Decydenta (weryfikowana +-5%).")
    parser.add_argument("--bull-upside", type=float, help="Potencjał wzrostu w scenariuszu Bull (%).")
    parser.add_argument("--base-upside", type=float, help="Potencjał wzrostu w scenariuszu Base (%).")
    parser.add_argument("--bear-downside", type=float, help="Spadek w scenariuszu Bear (%, musi być < 0).")
    parser.add_argument("--p-bull", type=float, default=0.25, help="Prawdopodobieństwo Bull (domyślnie 0.25).")
    parser.add_argument("--p-base", type=float, default=0.50, help="Prawdopodobieństwo Base (domyślnie 0.50).")
    parser.add_argument("--p-bear", type=float, default=0.25, help="Prawdopodobieństwo Bear (domyślnie 0.25).")
    parser.add_argument("--regime-file", type=Path, default=None, help="Opcjonalny plik JSON reżimu (domyślnie SQLite).")
    parser.add_argument("--override-regime", choices=["RISK_ON", "NEUTRAL", "RISK_OFF"], help="Ręczne wymuszenie reżimu.")
    parser.add_argument("--veto-flag", action="append", default=[], help="Flaga Macierzy Veto.")
    parser.add_argument("--earnings-guard-triggered", action="store_true", help="Aktywna Tarcza przed wynikami (<5d).")
    parser.add_argument("--db", type=Path, default=None, help="Override path to komitet.db.")
    parser.add_argument("--no-cache", action="store_true", help="Pomiń dzienny cache price_cache.")
    parser.add_argument("--dry-run", action="store_true", help="Nie zapisuj wyniku do tabeli decisions_history.")
    parser.add_argument("--output", type=Path, help="Opcjonalna ścieżka zapisu wyjściowego JSON.")
    parser.add_argument("--json", action="store_true", help="Wypisz wynik jako JSON na stdout.")
    args = parser.parse_args()

    try:
        if args.input_json:
            j_in = _load_judge_input_json(args.input_json)
            out_model = evaluate_judge_input(
                judge_input=j_in,
                regime_file=args.regime_file,
                override_regime=args.override_regime,
                db_path=args.db,
                use_cache=not args.no_cache,
                persist_to_db=not args.dry_run,
            )
            res = out_model.model_dump()
        else:
            required = [args.ticker, args.market, args.stock_type, args.currency, args.reported_price, args.bull_upside, args.base_upside, args.bear_downside]
            if any(v is None for v in required):
                raise FactCheckError(
                    "Podaj --input-json LUB komplet flag: --ticker, --market, --type, --currency, "
                    "--reported-price, --bull-upside, --base-upside, --bear-downside."
                )
            res = evaluate_decision(
                ticker=args.ticker,
                market=args.market,
                stock_type=args.stock_type,
                currency=args.currency,
                reported_price=args.reported_price,
                bull_upside_pct=args.bull_upside,
                base_upside_pct=args.base_upside,
                bear_downside_pct=args.bear_downside,
                p_bull=args.p_bull,
                p_base=args.p_base,
                p_bear=args.p_bear,
                regime_file=args.regime_file,
                override_regime=args.override_regime,
                veto_flags=args.veto_flag,
                earnings_guard_triggered=args.earnings_guard_triggered,
                db_path=args.db,
                use_cache=not args.no_cache,
                persist_to_db=not args.dry_run,
            )
    except FactCheckError as exc:
        print(f"[VALIDATION / FACT-CHECK ERROR — EXIT CODE {VALIDATION_EXIT_CODE}]\n{exc}", file=sys.stderr)
        sys.exit(VALIDATION_EXIT_CODE)
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(1)

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(res, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(format_stdout_summary(res))


if __name__ == "__main__":
    main()
