#!/usr/bin/env python3
"""Strict Pydantic v2 schemas for Decision Engine inputs & outputs (`schemas.py`).

Enforces anti-hallucination invariants before EV/Kelly calculations:
  - Sum of scenario probabilities (bull + base + bear) == 1.0 (tolerance 0.001)
  - bear.return_pct < 0
  - bull.return_pct > base.return_pct > bear.return_pct
  - Required currency (`PLN` for GPW / `.WA`, `USD` for NYSE / NASDAQ / USA)
  - Required positive `reported_price` (cross-checked against SQLite/market in decision_engine.py)
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class VetoChecks(BaseModel):
    """Structured Veto Matrix checklist evaluated before approving a position."""

    model_config = ConfigDict(extra="forbid")

    forensic_clean: bool = True
    lessons_learned_ok: bool = True
    no_dividend_from_debt: bool = True
    no_severe_insider_red_flag: bool = True
    earnings_guard_clear: bool = True
    flags: list[str] = Field(default_factory=list)

    def failed_flags(self) -> list[str]:
        reasons: list[str] = [f.strip() for f in self.flags if f and f.strip()]
        if not self.forensic_clean:
            reasons.append("Forensic Check niezaliczony (ostrzeżenie bilansowe/gotówkowe)")
        if not self.lessons_learned_ok:
            reasons.append("Naruszenie twardej reguły z agents/lessons_learned.md")
        if not self.no_dividend_from_debt:
            reasons.append("Dywidenda niepokryta z FCF (ryzyko wypłaty z długu)")
        if not self.no_severe_insider_red_flag:
            reasons.append("Krytyczna czerwona flaga Smart Money / insider selling")
        return reasons

    @property
    def passed(self) -> bool:
        return len(self.failed_flags()) == 0


class Scenario(BaseModel):
    """Single valuation scenario (Bull, Base, or Bear)."""

    model_config = ConfigDict(extra="forbid")

    return_pct: float = Field(..., description="Expected percentage return in this scenario (e.g. +35.0 or -15.0).")
    probability: float = Field(..., ge=0.0, le=1.0, description="Scenario probability in [0.0, 1.0].")
    rationale: str | None = Field(default=None, description="Optional concise scenario rationale.")


class JudgeInput(BaseModel):
    """Validated input submitted by Agent-Decydent to decision_engine.py."""

    model_config = ConfigDict(extra="forbid")

    ticker: str = Field(..., min_length=1, max_length=24)
    market: Literal["GPW", "NYSE", "NASDAQ", "USA"]
    stock_type: Literal["Value", "Growth"]
    currency: Literal["PLN", "USD"]
    reported_price: float = Field(..., gt=0.0, description="Current stock price cited by Judge (must match market within 5%).")
    bull: Scenario
    base: Scenario
    bear: Scenario
    veto_checks: VetoChecks = Field(default_factory=VetoChecks)
    earnings_guard_triggered: bool = False
    committee_score: float | None = Field(default=None, ge=0.0, le=10.0)
    thesis_summary: str | None = None

    @field_validator("ticker")
    @classmethod
    def _normalize_ticker(cls, v: str) -> str:
        t = v.strip().upper()
        if not t:
            raise ValueError("Ticker nie może być pusty.")
        return t

    @model_validator(mode="after")
    def _validate_invariants(self) -> "JudgeInput":
        # 1. Probability sum == 1.0 (tolerance 0.001)
        prob_sum = self.bull.probability + self.base.probability + self.bear.probability
        if abs(prob_sum - 1.0) > 0.001:
            raise ValueError(
                f"Suma prawdopodobieństw (bull + base + bear) musi wynosić 1.0 (tolerancja 0.001); podano {prob_sum:.6f}."
            )

        # 2. Bear scenario MUST be strictly negative
        if not (self.bear.return_pct < 0.0):
            raise ValueError(
                f"Scenariusz Bear musi mieć ujemny zwrot (bear.return_pct < 0); podano {self.bear.return_pct}."
            )

        # 3. Strict ordering: bull > base > bear
        if not (self.bull.return_pct > self.base.return_pct > self.bear.return_pct):
            raise ValueError(
                "Wymagana ścisła kolejność zwrotów: bull.return_pct > base.return_pct > bear.return_pct "
                f"(podano bull={self.bull.return_pct}, base={self.base.return_pct}, bear={self.bear.return_pct})."
            )

        # 4. Market <-> currency consistency
        is_gpw = self.market == "GPW" or self.ticker.endswith(".WA")
        expected_currency = "PLN" if is_gpw else "USD"
        if self.currency != expected_currency:
            raise ValueError(
                f"Niezgodna waluta dla {self.ticker} (rynek {self.market}): "
                f"oczekiwano '{expected_currency}', podano '{self.currency}'."
            )

        return self


class FactCheckResult(BaseModel):
    """Market fact-check result verifying Judge's currency and price against raw DB/provider data."""

    passed: bool
    source: str
    expected_currency: str
    reported_currency: str
    market_price: float
    reported_price: float
    price_deviation_pct: float
    max_allowed_deviation_pct: float = 5.0
    detail: str


class AppliedThresholds(BaseModel):
    min_ev_pct: float
    min_asymmetry: float
    kelly_multiplier: float
    max_position_pct: float
    allowed_types: list[str]
    block_growth: bool


class DecisionMetrics(BaseModel):
    ev_pct: float
    weighted_upside_pct: float
    bear_downside_pct: float
    asymmetry: float
    p_win: float
    p_loss: float
    full_kelly_pct: float


class SizingResult(BaseModel):
    full_kelly_pct: float
    kelly_multiplier: float
    fractional_kelly_raw_pct: float
    max_position_cap_pct: float
    recommended_position_pct: float


class DecisionOutput(BaseModel):
    """Validated quantitative decision payload returned by decision_engine.py."""

    evaluated_at_warsaw: str
    ticker: str
    market: str
    regime_market_bucket: Literal["GPW", "USA"]
    stock_type: Literal["Value", "Growth"]
    currency: Literal["PLN", "USD"]
    reported_price: float
    active_regime: Literal["RISK_ON", "NEUTRAL", "RISK_OFF"]
    regime_date: str | None = None
    regime_report_header: str | None = None
    applied_thresholds: AppliedThresholds
    fact_check: FactCheckResult
    scenarios: dict[str, float]
    metrics: DecisionMetrics
    checks: dict[str, bool]
    veto_matrix: dict[str, object]
    sizing: SizingResult
    status: Literal[
        "APPROVED",
        "REGIME_BLOCK_GROWTH",
        "HOLD_BEFORE_EARNINGS",
        "VETO_REJECTED",
        "REJECTED_THRESHOLDS",
    ]
    reasons: list[str]
