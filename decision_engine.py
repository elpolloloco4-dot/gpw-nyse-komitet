#!/usr/bin/env python3
"""Quantitative Decision Engine with Dynamic Market Regime Thresholds & Veto Matrix.

Reads `data/market_regime.json` (via `--regime-file`) and selects regime thresholds
according to the candidate's market (`GPW` -> `regime_gpw`, `NYSE`/`NASDAQ`/`USA` -> `regime_us`):

- RISK_ON:  EV >= 12.0%, Asymmetry >= 1.8, Kelly mult 0.25 (cap 5.0%), Value + Growth
- NEUTRAL:  EV >= 15.0%, Asymmetry >= 2.0, Kelly mult 0.20 (cap 3.5%), Value + Growth
- RISK_OFF: EV >= 20.0%, Asymmetry >= 2.5, Kelly mult 0.15 (cap 2.5%), Value ONLY
            (Growth stocks are hard-rejected with status `REGIME_BLOCK_GROWTH`).

CLI usage:
    python decision_engine.py --ticker MU --market NASDAQ --type Growth \
        --bull-upside 45 --base-upside 22 --bear-downside -14 \
        --p-bull 0.25 --p-base 0.50 --p-bear 0.25
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import regime_detector

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")
DEFAULT_REGIME_PATH = ROOT_DIR / "data" / "market_regime.json"
DEFAULT_CANDIDATES_PATH = ROOT_DIR / "data" / "candidates.json"


def normalize_market_bucket(market: str, ticker: str = "") -> str:
    """Map exchange/market label to regime bucket ('GPW' or 'USA')."""
    m = (market or "").strip().upper()
    t = (ticker or "").strip().upper()
    if m == "GPW" or m == "WSE" or m == "XWAR" or t.endswith(".WA"):
        return "GPW"
    return "USA"


def normalize_stock_type(stock_type: str) -> str:
    """Normalize strategy path to 'Value' or 'Growth'."""
    s = (stock_type or "").strip().lower()
    if "value" in s or "dywid" in s or "dividend" in s:
        return "Value"
    if "growth" in s or "wzrost" in s:
        return "Growth"
    raise ValueError(f"Nieznany typ spółki: {stock_type!r}. Oczekiwano 'Value' lub 'Growth'.")


def load_regime_context(
    regime_file: Path = DEFAULT_REGIME_PATH,
    override_regime: str | None = None,
) -> dict[str, Any]:
    """Load market_regime.json or construct an override regime context."""
    if override_regime:
        reg = override_regime.strip().upper()
        params = regime_detector.get_decision_params(reg)
        return {
            "date": datetime.now(timezone.utc).astimezone(WARSAW_TZ).strftime("%Y-%m-%d"),
            "regime_us": reg,
            "regime_gpw": reg,
            "global_regime": reg,
            "report_header": f"Reżim GPW: {reg} | Reżim USA: {reg} (symulacja)",
            "decision_params": {"USA": dict(params), "GPW": dict(params)},
            "source": "override",
        }

    if not regime_file.exists():
        raise FileNotFoundError(
            f"Brak pliku reżimu rynkowego: {regime_file}. Uruchom najpierw `python regime_detector.py`."
        )

    data = json.loads(regime_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or ("regime_us" not in data and "regime_gpw" not in data):
        raise ValueError(f"Nieprawidłowy format pliku reżimu: {regime_file}")
    return data


def resolve_regime_for_market(regime_data: dict[str, Any], market_bucket: str) -> tuple[str, dict[str, Any]]:
    """Select active regime and decision parameters for GPW or USA."""
    key = "regime_gpw" if market_bucket == "GPW" else "regime_us"
    active_regime = str(regime_data.get(key) or regime_data.get("global_regime") or "NEUTRAL").strip().upper()

    # Use canonical params from regime_detector, allowing overrides from JSON if present
    canonical = regime_detector.get_decision_params(active_regime)
    json_params = (regime_data.get("decision_params") or {}).get(market_bucket)
    if isinstance(json_params, dict):
        merged = {**canonical, **json_params}
    else:
        merged = canonical
    return active_regime, merged


def compute_scenario_metrics(
    bull_upside_pct: float,
    base_upside_pct: float,
    bear_downside_pct: float,
    p_bull: float = 0.25,
    p_base: float = 0.50,
    p_bear: float = 0.25,
) -> dict[str, float]:
    """Compute Expected Value (%), Upside/Downside Asymmetry, and Full Kelly (%)."""
    if p_bull < 0 or p_base < 0 or p_bear < 0:
        raise ValueError("Prawdopodobieństwa scenariuszy nie mogą być ujemne.")
    prob_sum = p_bull + p_base + p_bear
    if abs(prob_sum - 1.0) > 0.015:
        raise ValueError(f"Suma prawdopodobieństw musi wynosić 1.0 (podano {prob_sum:.3f}).")

    # Normalize bear downside to a negative return (%)
    bear_ret = -abs(float(bear_downside_pct))
    bull_ret = float(bull_upside_pct)
    base_ret = float(base_upside_pct)

    ev_pct = (p_bull * bull_ret) + (p_base * base_ret) + (p_bear * bear_ret)

    p_win = p_bull + p_base
    weighted_upside_pct = ((p_bull * bull_ret) + (p_base * base_ret)) / p_win if p_win > 0 else 0.0
    downside_abs = abs(bear_ret)

    if downside_abs <= 0:
        asymmetry = 99.0 if weighted_upside_pct > 0 else 0.0
    else:
        asymmetry = weighted_upside_pct / downside_abs

    if asymmetry > 0 and p_win > 0:
        full_kelly_frac = max(0.0, (p_win * asymmetry - p_bear) / asymmetry)
    else:
        full_kelly_frac = 0.0

    return {
        "ev_pct": round(ev_pct, 2),
        "weighted_upside_pct": round(weighted_upside_pct, 2),
        "bear_downside_pct": round(bear_ret, 2),
        "asymmetry": round(asymmetry, 2),
        "p_win": round(p_win, 3),
        "p_loss": round(p_bear, 3),
        "full_kelly_pct": round(full_kelly_frac * 100.0, 2),
    }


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
    regime_data: dict[str, Any] | None = None,
    regime_file: Path = DEFAULT_REGIME_PATH,
    override_regime: str | None = None,
    veto_flags: list[str] | None = None,
    earnings_guard_triggered: bool = False,
) -> dict[str, Any]:
    """Run full quantitative & regime-aware decision evaluation for a single stock."""
    t_up = ticker.strip().upper()
    market_bucket = normalize_market_bucket(market, t_up)
    norm_type = normalize_stock_type(stock_type)

    reg_ctx = regime_data if regime_data is not None else load_regime_context(regime_file, override_regime)
    active_regime, thresholds = resolve_regime_for_market(reg_ctx, market_bucket)

    metrics = compute_scenario_metrics(
        bull_upside_pct=bull_upside_pct,
        base_upside_pct=base_upside_pct,
        bear_downside_pct=bear_downside_pct,
        p_bull=p_bull,
        p_base=p_base,
        p_bear=p_bear,
    )

    min_ev = float(thresholds["min_ev_pct"])
    min_asym = float(thresholds["min_asymmetry"])
    kelly_mult = float(thresholds["kelly_multiplier"])
    max_cap = float(thresholds["max_position_pct"])
    allowed_types = list(thresholds["allowed_types"])
    block_growth = bool(thresholds.get("block_growth", False))

    ev_pass = metrics["ev_pct"] >= min_ev
    asym_pass = metrics["asymmetry"] >= min_asym

    raw_fractional_kelly_pct = round(metrics["full_kelly_pct"] * kelly_mult, 2)
    capped_kelly_pct = round(min(max_cap, raw_fractional_kelly_pct), 2)

    cleaned_vetos = [v.strip() for v in (veto_flags or []) if v and v.strip()]
    veto_passed = len(cleaned_vetos) == 0

    reasons: list[str] = []
    if block_growth and norm_type == "Growth":
        status = "REGIME_BLOCK_GROWTH"
        recommended_position_pct = 0.0
        reasons.append(
            f"Twardy filtr reżimu {active_regime}: spółki Growth są zablokowane (dozwolone wyłącznie Value z zaliczoną Macierzą Veto)."
        )
    elif earnings_guard_triggered:
        status = "HOLD_BEFORE_EARNINGS"
        recommended_position_pct = 0.0
        reasons.append("Aktywna Tarcza przed wynikami (< 5 dni roboczych do raportu kwartalnego) — odłóż do kolejki po wynikach.")
    elif not veto_passed:
        status = "VETO_REJECTED"
        recommended_position_pct = 0.0
        reasons.append(f"Odrzucono przez Macierz Veto: {'; '.join(cleaned_vetos)}.")
    elif not (ev_pass and asym_pass):
        status = "REJECTED_THRESHOLDS"
        recommended_position_pct = 0.0
        if not ev_pass:
            reasons.append(f"EV {metrics['ev_pct']:.2f}% poniżej progu {min_ev:.1f}% dla reżimu {active_regime}.")
        if not asym_pass:
            reasons.append(f"Asymetria {metrics['asymmetry']:.2f} poniżej progu {min_asym:.1f} dla reżimu {active_regime}.")
    else:
        status = "APPROVED"
        recommended_position_pct = capped_kelly_pct
        reasons.append(
            f"Spółka spełnia wszystkie progi dla {active_regime} (EV {metrics['ev_pct']:.2f}% >= {min_ev:.1f}%, "
            f"Asymetria {metrics['asymmetry']:.2f} >= {min_asym:.1f}) i przechodzi Macierz Veto."
        )

    applied_thresholds = {
        "min_ev_pct": min_ev,
        "min_asymmetry": min_asym,
        "kelly_multiplier": kelly_mult,
        "max_position_pct": max_cap,
        "allowed_types": allowed_types,
        "block_growth": block_growth,
    }

    return {
        "evaluated_at_warsaw": datetime.now(timezone.utc).astimezone(WARSAW_TZ).strftime("%Y-%m-%d %H:%M %Z"),
        "ticker": t_up,
        "market": market.strip().upper(),
        "regime_market_bucket": market_bucket,
        "stock_type": norm_type,
        "active_regime": active_regime,
        "regime_date": reg_ctx.get("date"),
        "regime_report_header": reg_ctx.get("report_header"),
        "applied_thresholds": applied_thresholds,
        "scenarios": {
            "bull_upside_pct": float(bull_upside_pct),
            "base_upside_pct": float(base_upside_pct),
            "bear_downside_pct": metrics["bear_downside_pct"],
            "p_bull": float(p_bull),
            "p_base": float(p_base),
            "p_bear": float(p_bear),
        },
        "metrics": metrics,
        "checks": {
            "type_allowed_in_regime": not (block_growth and norm_type == "Growth"),
            "ev_pass": ev_pass,
            "asymmetry_pass": asym_pass,
            "earnings_guard_clear": not earnings_guard_triggered,
            "veto_matrix_passed": veto_passed,
        },
        "veto_matrix": {
            "passed": veto_passed,
            "flags": cleaned_vetos,
        },
        "sizing": {
            "full_kelly_pct": metrics["full_kelly_pct"],
            "kelly_multiplier": kelly_mult,
            "fractional_kelly_raw_pct": raw_fractional_kelly_pct,
            "max_position_cap_pct": max_cap,
            "recommended_position_pct": recommended_position_pct,
        },
        "status": status,
        "reasons": reasons,
    }


def _enrich_from_candidates_file(ticker: str, candidates_path: Path) -> tuple[bool, list[str]]:
    """Optionally read earnings_guard & critical forensic flags for ticker from data/candidates.json."""
    if not candidates_path.exists():
        return False, []
    try:
        items = json.loads(candidates_path.read_text(encoding="utf-8"))
    except Exception:
        return False, []
    if not isinstance(items, list):
        return False, []

    t_up = ticker.strip().upper()
    for c in items:
        if str(c.get("ticker", "")).upper() == t_up:
            eg = bool((c.get("earnings_guard") or {}).get("guard_triggered", False))
            forensic_flags = list((c.get("forensic") or {}).get("red_flags") or [])
            return eg, forensic_flags
    return False, []


def format_stdout_summary(res: dict[str, Any]) -> str:
    """Format a readable Polish stdout summary including active_regime and applied thresholds."""
    th = res["applied_thresholds"]
    m = res["metrics"]
    sz = res["sizing"]
    lines = [
        f"=== DECISION ENGINE: {res['ticker']} ({res['market']} | {res['stock_type']}) ===",
        f"Aktywny reżim ({res['regime_market_bucket']}): {res['active_regime']}"
        + (f" [{res['regime_report_header']}]" if res.get("regime_report_header") else ""),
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Dynamic Decision Engine (EV, Asymmetry, Fractional Kelly, Veto Matrix, Market Regime)."
    )
    parser.add_argument("--ticker", required=True, help="Ticker spółki (np. MU, ALR.WA).")
    parser.add_argument("--market", required=True, help="Rynek: GPW, NYSE, NASDAQ lub USA.")
    parser.add_argument("--type", dest="stock_type", required=True, help="Typ okazji: Value lub Growth.")
    parser.add_argument("--bull-upside", type=float, required=True, help="Potencjał wzrostu w scenariuszu Bull (%).")
    parser.add_argument("--base-upside", type=float, required=True, help="Potencjał wzrostu w scenariuszu Base (%).")
    parser.add_argument("--bear-downside", type=float, required=True, help="Spadek w scenariuszu Bear (%, np. -15).")
    parser.add_argument("--p-bull", type=float, default=0.25, help="Prawdopodobieństwo Bull (domyślnie 0.25).")
    parser.add_argument("--p-base", type=float, default=0.50, help="Prawdopodobieństwo Base (domyślnie 0.50).")
    parser.add_argument("--p-bear", type=float, default=0.25, help="Prawdopodobieństwo Bear (domyślnie 0.25).")
    parser.add_argument(
        "--regime-file",
        type=Path,
        default=DEFAULT_REGIME_PATH,
        help="Ścieżka do pliku market_regime.json (domyślnie data/market_regime.json).",
    )
    parser.add_argument(
        "--override-regime",
        choices=["RISK_ON", "NEUTRAL", "RISK_OFF"],
        help="Opcjonalne ręczne wymuszenie reżimu (np. do symulacji).",
    )
    parser.add_argument(
        "--veto-flag",
        action="append",
        default=[],
        help="Flaga Macierzy Veto (można podać wielokrotnie).",
    )
    parser.add_argument(
        "--earnings-guard-triggered",
        action="store_true",
        help="Oznacz, że aktywna jest Tarcza przed wynikami (<5 dni roboczych).",
    )
    parser.add_argument(
        "--from-candidates",
        type=Path,
        help="Opcjonalnie wczytaj earnings_guard z data/candidates.json dla tego tickera.",
    )
    parser.add_argument("--output", type=Path, help="Opcjonalna ścieżka zapisu wyjściowego JSON.")
    parser.add_argument("--json", action="store_true", help="Wypisz wynik wyłącznie jako JSON na stdout.")
    args = parser.parse_args()

    eg_triggered = args.earnings_guard_triggered
    vetos = list(args.veto_flag or [])
    if args.from_candidates:
        c_eg, _ = _enrich_from_candidates_file(args.ticker, args.from_candidates)
        eg_triggered = eg_triggered or c_eg

    try:
        res = evaluate_decision(
            ticker=args.ticker,
            market=args.market,
            stock_type=args.stock_type,
            bull_upside_pct=args.bull_upside,
            base_upside_pct=args.base_upside,
            bear_downside_pct=args.bear_downside,
            p_bull=args.p_bull,
            p_base=args.p_base,
            p_bear=args.p_bear,
            regime_file=args.regime_file,
            override_regime=args.override_regime,
            veto_flags=vetos,
            earnings_guard_triggered=eg_triggered,
        )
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
