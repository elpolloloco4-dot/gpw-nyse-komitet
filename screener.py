#!/usr/bin/env python3
"""Agent 1 (Screener): Daily GPW + NYSE/Nasdaq Value/Dividend & Growth Stock Screener.

Implements the exact criteria from agents/1_screener.md:
- Hard exclusions:
  * Companies headquartered or primarily operating in China / Hong Kong / Macau,
    including US-listed Chinese ADRs and VIE structures.
  * Early-stage / pre-revenue biotechnology companies without commercial revenues.
  * Illiquid / small caps: Market Cap < 200M PLN (GPW) or < 1B USD (NYSE/Nasdaq).
- Path A (Value / Dividend):
  * P/E < 15 (GPW) or < 18 (USA) with positive earnings.
  * Dividend Yield > 4% (GPW) or > 3% (USA).
  * Opportunity signal: 30-day price drop >= 5% OR within 12% of 52-week low
    with stable/growing financials.
- Path B (Growth):
  * Revenue Growth YoY > 15%.
  * Positive EPS growth OR positive Free Cash Flow (FCF).
  * PEG < 2.0 (positive) and Debt/Equity < 1.0 (positive equity).

Outputs:
- data/candidates.json       : JSON list of top 3-5 candidates (or [] if none match)
- data/screener_audit.json   : Detailed screening audit and rejection breakdown
"""

from __future__ import annotations

import argparse
import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf
from yfinance import EquityQuery

import data_provider
import db
import earnings_guard
import enrichment
import history_manager

ROOT_DIR = Path(__file__).resolve().parent
WARSAW_TZ = ZoneInfo("Europe/Warsaw")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("screener")

# --- Thresholds matching agents/1_screener.md ---
MIN_MCAP_GPW_PLN = 200_000_000          # 200 mln PLN
MIN_MCAP_US_USD = 1_000_000_000         # 1 mld USD
MIN_GPW_NONINDEX_TURNOVER_PLN = 100_000  # 100 tys. PLN avg daily turnover

# Path A: Value / Dividend
MAX_PE_GPW = 15.0
MAX_PE_US = 18.0
MIN_DIV_YIELD_GPW_PCT = 4.0
MIN_DIV_YIELD_US_PCT = 3.0
MAX_SANE_DIV_YIELD_PCT = 25.0           # Guard against stale Yahoo Finance data spikes
VALUE_MIN_30D_DROP_PCT = -5.0           # <= -5.0% in last 30 days
VALUE_MAX_DIST_52W_LOW_PCT = 12.0       # Within +12% of 52-week low

# Path B: Growth
MIN_REVENUE_GROWTH_YOY = 0.15           # > 15%
MAX_PEG = 2.0                           # < 2.0
MAX_DEBT_TO_EQUITY = 1.0                # < 1.0

US_EXCHANGE_MAP = {
    "NYQ": "NYSE",
    "NYSE": "NYSE",
    "NMS": "NASDAQ",
    "NGM": "NASDAQ",
    "NCM": "NASDAQ",
    "NAS": "NASDAQ",
    "NASDAQ": "NASDAQ",
    "ASE": "NYSE",
    "PCX": "NYSE",
}


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def check_china_hk_vie_exclusion(
    ticker: str,
    info: dict[str, Any],
    exclusions: dict[str, Any],
) -> tuple[bool, str | None]:
    """Return (True, reason) if company is Chinese/HK/Macau or a China VIE/ADR."""
    base_ticker = ticker.upper().split(".")[0]
    hard_list = {t.upper() for t in exclusions.get("hard_excluded_tickers", [])}
    if base_ticker in hard_list:
        return True, f"hard_blocklist:{base_ticker}"

    country = (info.get("country") or "").strip()
    excluded_countries = {c.lower() for c in exclusions.get("excluded_countries", [])}
    if country.lower() in excluded_countries:
        return True, f"country:{country}"

    website = (info.get("website") or "").lower().strip()
    for suffix in exclusions.get("china_hk_domain_suffixes", []):
        if website.endswith(suffix) or f"{suffix}/" in website:
            return True, f"website_domain:{suffix}"

    location_blob = " ".join(
        str(info.get(k) or "") for k in ("city", "state", "address1", "address2")
    ).lower()
    for kw in (
        "hong kong", "shanghai", "beijing", "shenzhen",
        "guangzhou", "hangzhou", "china", "prc", "macau",
    ):
        if kw in location_blob:
            return True, f"address_keyword:{kw}"

    summary = (info.get("longBusinessSummary") or "").lower()
    vie_havens = {c.lower() for c in exclusions.get("vie_havens_requiring_summary_check", [])}
    keywords = [k.lower() for k in exclusions.get("china_hk_summary_keywords", [])]

    if country.lower() in vie_havens or not country:
        for kw in keywords:
            if kw in summary:
                return True, f"vie_haven({country})+summary:{kw}"
    else:
        for strict_kw in (
            "variable interest entity",
            "prc subsidiaries",
            "headquartered in china",
            "headquartered in hong kong",
            "headquartered in the people's republic of china",
            "primarily operates in china",
            "primarily operates in the people's republic of china",
            "based in shanghai",
            "based in beijing",
            "based in shenzhen",
            "based in hong kong",
        ):
            if strict_kw in summary:
                return True, f"summary_prc_vie:{strict_kw}"

    return False, None


def check_early_biotech_exclusion(
    market: str,
    info: dict[str, Any],
    exclusions: dict[str, Any],
) -> tuple[bool, str | None]:
    """Return (True, reason) if company is an early-stage/pre-revenue biotech."""
    industry = (info.get("industry") or "").strip()
    sector = (info.get("sector") or "").strip()
    summary = (info.get("longBusinessSummary") or "").lower()
    biotech_industries = {
        i.lower() for i in exclusions.get("biotech_industries", ["Biotechnology"])
    }

    is_biotech = industry.lower() in biotech_industries or (
        sector.lower() == "healthcare"
        and any(w in summary for w in ("biopharmaceutical", "biotechnology", "therapeutics"))
    )
    if not is_biotech:
        return False, None

    total_rev = info.get("totalRevenue")
    rev_min_cfg = exclusions.get("biotech_commercial_revenue_min", {})
    min_rev = float(
        rev_min_cfg.get("GPW_PLN", 20_000_000)
        if market == "GPW"
        else rev_min_cfg.get("US_USD", 50_000_000)
    )

    if total_rev is None or float(total_rev) < min_rev:
        return True, f"biotech_low_or_no_revenue:{total_rev}"

    early_kws = [k.lower() for k in exclusions.get("biotech_early_stage_keywords", [])]
    matched_early = [k for k in early_kws if k in summary]
    if matched_early:
        net_income = info.get("netIncomeToCommon") or 0
        fcf = info.get("freeCashflow") or 0
        if float(net_income) <= 0 and float(fcf) <= 0:
            return True, f"biotech_clinical_stage:{matched_early[0]}"

    return False, None


def normalize_debt_to_equity(info: dict[str, Any]) -> tuple[float | None, bool]:
    """Return (debt_to_equity_ratio, has_negative_equity).

    yfinance returns `debtToEquity` as a percentage (e.g. 45.2 means 0.452x).
    """
    raw_de = info.get("debtToEquity")
    if raw_de is not None:
        try:
            val = float(raw_de)
            if val < 0:
                return None, True
            return round(val / 100.0, 3), False
        except (ValueError, TypeError):
            pass

    total_debt = info.get("totalDebt")
    if total_debt is not None:
        try:
            if float(total_debt) == 0.0:
                return 0.0, False
        except (ValueError, TypeError):
            pass

    return None, False


def resolve_peg_ratio(info: dict[str, Any]) -> tuple[float | None, str]:
    """Resolve PEG ratio from Yahoo info or compute fallback P/E / EPS growth (%)."""
    for key in ("trailingPegRatio", "pegRatio"):
        val = info.get(key)
        if val is not None:
            try:
                fval = float(val)
                if 0 < fval < 50:
                    return round(fval, 2), f"yfinance:{key}"
            except (ValueError, TypeError):
                pass

    pe = info.get("forwardPE") or info.get("trailingPE")
    growth = info.get("earningsGrowth") or info.get("earningsQuarterlyGrowth")
    if pe is not None and growth is not None:
        try:
            pe_f = float(pe)
            growth_pct = float(growth) * 100.0
            if pe_f > 0 and growth_pct > 5.0:
                peg = pe_f / growth_pct
                if 0 < peg < 50:
                    return round(peg, 2), "calculated:pe_over_eps_growth"
        except (ValueError, TypeError):
            pass

    return None, "missing"


def resolve_dividend_yield_pct(info: dict[str, Any], price: float) -> float | None:
    """Resolve dividend yield as a percentage (e.g. 5.2 means 5.2%).

    Handles yfinance inconsistencies where `dividendYield` may be in % (5.2)
    while `trailingAnnualDividendYield` is a decimal fraction (0.052).
    Prefers exact calculation from `dividendRate / price` or `trailingAnnualDividendRate / price`.
    """
    if price > 0:
        for rate_key in ("dividendRate", "trailingAnnualDividendRate"):
            rate = info.get(rate_key)
            if rate is not None:
                try:
                    rate_f = float(rate)
                    if rate_f > 0:
                        pct = (rate_f / price) * 100.0
                        if 0 < pct <= MAX_SANE_DIV_YIELD_PCT:
                            return round(pct, 2)
                except (ValueError, TypeError):
                    pass

    trailing_y = info.get("trailingAnnualDividendYield")
    if trailing_y is not None:
        try:
            val = float(trailing_y)
            if val > 0:
                pct = val * 100.0 if val < 0.35 else val
                if 0 < pct <= MAX_SANE_DIV_YIELD_PCT:
                    return round(pct, 2)
        except (ValueError, TypeError):
            pass

    raw_y = info.get("dividendYield")
    if raw_y is not None:
        try:
            val = float(raw_y)
            if val > 0:
                # In yfinance >=0.2.54 dividendYield is usually already in % (e.g., 4.85)
                pct = val * 100.0 if val < 0.35 else val
                if 0 < pct <= MAX_SANE_DIV_YIELD_PCT:
                    return round(pct, 2)
        except (ValueError, TypeError):
            pass

    return None


def fetch_30d_change_pct(
    tk_or_ticker: yf.Ticker | str,
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> float | None:
    """Fetch ~30-calendar-day price change (%) via data_provider (Stooq GPW first + SQLite cache)."""
    try:
        ticker = tk_or_ticker if isinstance(tk_or_ticker, str) else str(getattr(tk_or_ticker, "ticker", ""))
        if ticker:
            ohlcv = data_provider.get_ohlcv(ticker, period_days=60, use_cache=use_cache, db_path=db_path, min_rows=5)
            if ohlcv and ohlcv.get("change_30d_pct") is not None:
                return float(ohlcv["change_30d_pct"])
    except Exception:
        pass
    return None


def passes_value_fundamentals(
    market: str,
    info: dict[str, Any],
    price: float,
) -> tuple[bool, float | None, float | None]:
    """Quick pre-check for Path A fundamentals (P/E + positive earnings + dividend yield)."""
    pe_raw = info.get("trailingPE")
    if pe_raw is None:
        return False, None, None
    try:
        pe = float(pe_raw)
    except (ValueError, TypeError):
        return False, None, None

    max_pe = MAX_PE_GPW if market == "GPW" else MAX_PE_US
    if pe <= 0 or pe >= max_pe:
        return False, None, None

    trailing_eps = info.get("trailingEps")
    net_income = info.get("netIncomeToCommon")
    has_positive_earnings = (
        (trailing_eps is not None and float(trailing_eps) > 0)
        or (net_income is not None and float(net_income) > 0)
    )
    if not has_positive_earnings:
        return False, None, None

    div_yield_pct = resolve_dividend_yield_pct(info, price)
    min_div = MIN_DIV_YIELD_GPW_PCT if market == "GPW" else MIN_DIV_YIELD_US_PCT
    if div_yield_pct is None or div_yield_pct <= min_div:
        return False, None, None

    return True, pe, div_yield_pct


def evaluate_value_path(
    market: str,
    info: dict[str, Any],
    price: float,
    change_30d_pct: float | None,
) -> dict[str, Any] | None:
    """Evaluate Path A: Value / Dividend criteria. Returns metrics dict if passed, else None."""
    ok, pe, div_yield_pct = passes_value_fundamentals(market, info, price)
    if not ok or pe is None or div_yield_pct is None:
        return None

    max_pe = MAX_PE_GPW if market == "GPW" else MAX_PE_US

    # Opportunity signal: 30d drop >= 5% OR near 52w low with stable/growing results
    low_52w = info.get("fiftyTwoWeekLow")
    dist_52w_low_pct: float | None = None
    if low_52w is not None and float(low_52w) > 0:
        dist_52w_low_pct = round(((price - float(low_52w)) / float(low_52w)) * 100.0, 2)

    rev_growth = info.get("revenueGrowth")
    eps_growth = info.get("earningsGrowth")
    if eps_growth is None:
        eps_growth = info.get("earningsQuarterlyGrowth")

    stable_or_growing = (
        (rev_growth is not None and float(rev_growth) >= 0.0)
        or (eps_growth is not None and float(eps_growth) >= 0.0)
    )

    signal_30d_drop = change_30d_pct is not None and change_30d_pct <= VALUE_MIN_30D_DROP_PCT
    signal_near_low = (
        dist_52w_low_pct is not None
        and dist_52w_low_pct <= VALUE_MAX_DIST_52W_LOW_PCT
        and stable_or_growing
    )
    if not (signal_30d_drop or signal_near_low):
        return None

    signals: list[str] = []
    if signal_30d_drop:
        signals.append(f"spadek_30d({change_30d_pct:+.1f}%)")
    if signal_near_low:
        signals.append(f"blisko_52w_min(+{dist_52w_low_pct:.1f}%)")

    # Composite Value score (0..100 scale)
    pe_score = max(0.0, (max_pe - pe) / max_pe) * 35.0
    div_score = min(div_yield_pct, 12.0) * 3.0
    dip_score = min(abs(change_30d_pct or 0.0), 20.0) * 1.0 if signal_30d_drop else 6.0
    stability_bonus = 10.0 if stable_or_growing else 0.0
    score = round(pe_score + div_score + dip_score + stability_bonus, 2)

    return {
        "pe_trailing": round(pe, 2),
        "dividend_yield_pct": div_yield_pct,
        "dist_from_52w_low_pct": dist_52w_low_pct,
        "value_signals": signals,
        "value_score": score,
    }


def evaluate_growth_path(info: dict[str, Any]) -> dict[str, Any] | None:
    """Evaluate Path B: Growth criteria. Returns metrics dict if passed, else None."""
    rev_growth = info.get("revenueGrowth")
    if rev_growth is None:
        return None
    rev_growth_f = float(rev_growth)
    if rev_growth_f <= MIN_REVENUE_GROWTH_YOY:
        return None

    eps_growth = info.get("earningsGrowth")
    if eps_growth is None:
        eps_growth = info.get("earningsQuarterlyGrowth")
    fcf = info.get("freeCashflow")

    has_pos_eps_growth = eps_growth is not None and float(eps_growth) > 0
    has_pos_fcf = fcf is not None and float(fcf) > 0
    if not (has_pos_eps_growth or has_pos_fcf):
        return None

    peg, peg_source = resolve_peg_ratio(info)
    if peg is None or peg <= 0 or peg >= MAX_PEG:
        return None

    de_ratio, neg_equity = normalize_debt_to_equity(info)
    if neg_equity or de_ratio is None or de_ratio >= MAX_DEBT_TO_EQUITY:
        return None

    # Composite Growth score (0..100 scale)
    rev_score = min(rev_growth_f * 100.0, 100.0) * 0.40
    peg_score = max(0.0, (MAX_PEG - peg) / MAX_PEG) * 30.0
    balance_score = max(0.0, (MAX_DEBT_TO_EQUITY - de_ratio) / MAX_DEBT_TO_EQUITY) * 15.0
    profit_bonus = (8.0 if has_pos_eps_growth else 0.0) + (7.0 if has_pos_fcf else 0.0)
    score = round(rev_score + peg_score + balance_score + profit_bonus, 2)

    return {
        "revenue_growth_yoy_pct": round(rev_growth_f * 100.0, 1),
        "eps_growth_yoy_pct": round(float(eps_growth) * 100.0, 1) if eps_growth is not None else None,
        "free_cash_flow_mln": round(float(fcf) / 1_000_000, 1) if fcf is not None else None,
        "peg": peg,
        "peg_source": peg_source,
        "debt_to_equity": de_ratio,
        "growth_score": score,
    }


def fetch_dynamic_screener_tickers(market: str, max_count: int = 80) -> list[str]:
    """Discover extra tickers dynamically via Yahoo Finance EquityQuery (strictly GPW / NYSE / NASDAQ)."""
    tickers: list[str] = []
    queries: list[EquityQuery] = []
    if market == "GPW":
        queries.append(
            EquityQuery(
                "and",
                [
                    EquityQuery("eq", ["region", "pl"]),
                    EquityQuery("gt", ["intradaymarketcap", MIN_MCAP_GPW_PLN]),
                ],
            )
        )
    else:
        queries.append(
            EquityQuery(
                "and",
                [
                    EquityQuery("eq", ["region", "us"]),
                    EquityQuery("gt", ["intradaymarketcap", MIN_MCAP_US_USD]),
                    EquityQuery("gt", ["quarterlyrevenuegrowth.quarterly", 15]),
                    EquityQuery("lt", ["totaldebtequity.lasttwelvemonths", 100]),
                ],
            )
        )
        queries.append(
            EquityQuery(
                "and",
                [
                    EquityQuery("eq", ["region", "us"]),
                    EquityQuery("gt", ["intradaymarketcap", MIN_MCAP_US_USD]),
                    EquityQuery("lt", ["peratio.lasttwelvemonths", MAX_PE_US]),
                    EquityQuery("gt", ["forward_dividend_yield", MIN_DIV_YIELD_US_PCT]),
                ],
            )
        )

    for q_obj in queries:
        try:
            resp = yf.screen(q_obj, size=min(max_count, 250))
            for item in resp.get("quotes", []):
                sym = (item.get("symbol") or "").upper()
                exch = (item.get("exchange") or "").upper()
                if not sym:
                    continue
                if market == "GPW":
                    # Only regular WSE stocks (3-letter Polish tickers, avoid GlobalConnect cross-listings)
                    base = sym.split(".")[0]
                    if sym.endswith(".WA") and len(base) == 3:
                        tickers.append(sym)
                elif market == "USA":
                    # Strictly NYSE / NASDAQ (exclude OTC/Pink Sheets like *F/*Y)
                    if (
                        "." not in sym
                        and "^" not in sym
                        and exch in US_EXCHANGE_MAP
                        and len(sym) <= 4
                    ):
                        tickers.append(sym)
        except Exception as exc:
            logger.info("Dynamic yf.screen(%s) skipped (%s)", market, type(exc).__name__)
    return list(dict.fromkeys(tickers))


def evaluate_ticker(
    ticker: str,
    market: str,
    index_group: str,
    on_watchlist: bool,
    exclusions: dict[str, Any],
    use_cache: bool = True,
    db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Fetch fundamentals for a ticker via data_provider and evaluate exclusions + Value & Growth paths."""
    try:
        info = data_provider.get_fundamentals(ticker, use_cache=use_cache, db_path=db_path)
        price_raw = info.get("regularMarketPrice") or info.get("currentPrice")
        if not info or price_raw is None:
            return {"status": "skip", "reason": "no_price_or_info", "ticker": ticker}

        quote_type = (info.get("quoteType") or "").upper()
        if quote_type and quote_type != "EQUITY":
            return {"status": "skip", "reason": f"quote_type:{quote_type}", "ticker": ticker}

        # Reject US OTC / non-NYSE/NASDAQ listings
        raw_exchange = (info.get("exchange") or "").upper()
        if market == "USA" and raw_exchange and raw_exchange not in US_EXCHANGE_MAP:
            return {"status": "skip", "reason": f"non_nyse_nasdaq:{raw_exchange}", "ticker": ticker}

        # 1. Hard exclusion: China / HK / Macau / ADR / VIE
        is_cn, cn_reason = check_china_hk_vie_exclusion(ticker, info, exclusions)
        if is_cn:
            return {
                "status": "excluded_china_hk",
                "reason": cn_reason,
                "ticker": ticker,
                "name": info.get("shortName"),
            }

        # 2. Hard exclusion: early-stage biotech
        is_bio, bio_reason = check_early_biotech_exclusion(market, info, exclusions)
        if is_bio:
            return {
                "status": "excluded_biotech",
                "reason": bio_reason,
                "ticker": ticker,
                "name": info.get("shortName"),
            }

        # 3. Hard exclusion: Market Cap & liquidity
        mcap = info.get("marketCap")
        if mcap is None:
            return {"status": "fail", "reason": "missing_mcap", "ticker": ticker}
        mcap_f = float(mcap)
        if market == "GPW" and mcap_f < MIN_MCAP_GPW_PLN:
            return {"status": "fail", "reason": "mcap_below_200m_pln", "ticker": ticker}
        if market == "USA" and mcap_f < MIN_MCAP_US_USD:
            return {"status": "fail", "reason": "mcap_below_1b_usd", "ticker": ticker}

        price = float(price_raw)
        avg_vol = float(info.get("averageVolume") or info.get("averageDailyVolume10Day") or 0)
        avg_turnover = price * avg_vol
        op_margin_raw = info.get("operatingMargins")
        op_margin_pct = round(float(op_margin_raw) * 100.0, 1) if op_margin_raw is not None else None
        snapshot: dict[str, Any] = {
            "ticker": ticker,
            "name": info.get("shortName") or info.get("longName") or ticker,
            "market_bucket": market,
            "sector": info.get("sector"),
            "industry": info.get("industry"),
            "market_cap_mln": round(mcap_f / 1_000_000, 1),
            "pe_trailing": round(float(info["trailingPE"]), 2) if info.get("trailingPE") else None,
            "pe_forward": round(float(info["forwardPE"]), 2) if info.get("forwardPE") else None,
            "operating_margin_pct": op_margin_pct,
            "revenue_growth_yoy_pct": (
                round(float(info["revenueGrowth"]) * 100.0, 1)
                if info.get("revenueGrowth") is not None
                else None
            ),
        }

        if market == "GPW" and index_group == "gpw_other_liquid" and avg_turnover < MIN_GPW_NONINDEX_TURNOVER_PLN:
            return {"status": "fail", "reason": "low_gpw_liquidity", "ticker": ticker, "snapshot": snapshot}

        # 4. Pre-check fundamentals BEFORE downloading OHLCV price history (huge speedup!)
        value_pre_ok, _, _ = passes_value_fundamentals(market, info, price)
        gro_res = evaluate_growth_path(info)

        if not value_pre_ok and not gro_res:
            return {"status": "fail", "reason": "failed_value_and_growth", "ticker": ticker, "snapshot": snapshot}

        # Fetch OHLCV via data_provider (Stooq-first for GPW + SQLite price_cache)
        ohlcv = data_provider.get_ohlcv(ticker, period_days=250, use_cache=use_cache, db_path=db_path, min_rows=5)
        change_30d_pct = float(ohlcv["change_30d_pct"]) if (ohlcv and ohlcv.get("change_30d_pct") is not None) else None
        if ohlcv and ohlcv.get("latest_close") and market == "GPW" and ohlcv.get("source") == "stooq":
            price = float(ohlcv["latest_close"])
            if ohlcv.get("low_52w"):
                info = {**info, "fiftyTwoWeekLow": ohlcv["low_52w"], "fiftyTwoWeekHigh": ohlcv["high_52w"]}
        val_res = evaluate_value_path(market, info, price, change_30d_pct) if value_pre_ok else None

        if not val_res and not gro_res:
            return {"status": "fail", "reason": "value_no_dip_signal", "ticker": ticker, "snapshot": snapshot}

        matched_paths: list[str] = []
        if val_res:
            matched_paths.append("Value")
        if gro_res:
            matched_paths.append("Growth")

        path_label = "+".join(matched_paths)
        composite_score = max(
            val_res["value_score"] if val_res else 0.0,
            gro_res["growth_score"] if gro_res else 0.0,
        )
        if val_res and gro_res:
            composite_score = round(min(100.0, composite_score + 10.0), 2)

        market_label = "GPW" if market == "GPW" else US_EXCHANGE_MAP.get(raw_exchange, "NYSE/NASDAQ")

        de_ratio, _ = normalize_debt_to_equity(info)
        peg, peg_source = resolve_peg_ratio(info)
        div_yield = resolve_dividend_yield_pct(info, price)
        low_52w = info.get("fiftyTwoWeekLow")
        high_52w = info.get("fiftyTwoWeekHigh")
        dist_52w_low = (
            round(((price - float(low_52w)) / float(low_52w)) * 100.0, 2)
            if low_52w is not None and float(low_52w) > 0
            else None
        )

        candidate: dict[str, Any] = {
            "ticker": ticker,
            "name": info.get("shortName") or info.get("longName") or ticker,
            "market": market_label,
            "market_bucket": market,
            "path": path_label,
            "matched_paths": matched_paths,
            "on_watchlist": on_watchlist,
            "currency": info.get("currency"),
            "price": round(price, 2),
            "change_30d_pct": change_30d_pct,
            "fifty_two_week_low": round(float(low_52w), 2) if low_52w else None,
            "fifty_two_week_high": round(float(high_52w), 2) if high_52w else None,
            "dist_from_52w_low_pct": dist_52w_low,
            "market_cap_mln": round(mcap_f / 1_000_000, 1),
            "pe_trailing": round(float(info["trailingPE"]), 2) if info.get("trailingPE") else None,
            "pe_forward": round(float(info["forwardPE"]), 2) if info.get("forwardPE") else None,
            "operating_margin_pct": op_margin_pct,
            "dividend_yield_pct": div_yield,
            "revenue_growth_yoy_pct": (
                round(float(info["revenueGrowth"]) * 100.0, 1)
                if info.get("revenueGrowth") is not None
                else None
            ),
            "eps_growth_yoy_pct": (
                round(float(info.get("earningsGrowth") or info.get("earningsQuarterlyGrowth")) * 100.0, 1)
                if (info.get("earningsGrowth") is not None or info.get("earningsQuarterlyGrowth") is not None)
                else None
            ),
            "free_cash_flow_mln": (
                round(float(info["freeCashflow"]) / 1_000_000, 1)
                if info.get("freeCashflow") is not None
                else None
            ),
            "peg": peg,
            "peg_source": peg_source,
            "debt_to_equity": de_ratio,
            "value_signals": val_res["value_signals"] if val_res else [],
            "sector": info.get("sector"),
            "industry": info.get("industry"),
            "country": info.get("country"),
            "score": composite_score,
            "yahoo_url": f"https://finance.yahoo.com/quote/{ticker}",
        }
        return {"status": "pass", "candidate": candidate, "snapshot": snapshot}
    except Exception as exc:
        return {"status": "error", "reason": str(exc)[:120], "ticker": ticker}


def apply_enrichment_score_adjustments(candidate: dict[str, Any]) -> dict[str, Any]:
    """Apply transparent Smart Money, Peer Valuation, Analyst Revisions, and Forensic score deltas."""
    delta = 0.0
    notes: list[str] = []

    sm = candidate.get("smart_money") or {}
    sm_flags = sm.get("flags") or []
    if any(f.startswith("insider_buying_90d") for f in sm_flags):
        delta += 4.0
        notes.append("+4.0 Smart Money: zakupy insiderów 90d")
    if any(f.startswith("heavy_insider_selling_90d") for f in sm_flags):
        delta -= 3.0
        notes.append("-3.0 Smart Money: nasilona sprzedaż insiderów 90d")
    if any(f.startswith("high_short_interest") or f.startswith("knf_active_short_positions") for f in sm_flags):
        delta -= 2.5
        notes.append("-2.5 Smart Money: wysoka krótka sprzedaż")

    peers = candidate.get("peer_comparison") or {}
    pe_vs_peers = peers.get("pe_vs_peers_pct")
    if pe_vs_peers is not None and pe_vs_peers <= -20.0:
        delta += 3.0
        notes.append(f"+3.0 Peers: dyskonto P/E {pe_vs_peers:.1f}% do branży")

    revs = candidate.get("analyst_revisions") or {}
    if revs.get("signal") == "positive_revisions":
        delta += 3.0
        notes.append("+3.0 Rewizje EPS w górę (30d)")
    elif revs.get("signal") == "negative_revisions":
        delta -= 3.0
        notes.append("-3.0 Rewizje EPS w dół (30d)")

    forensic = candidate.get("forensic_check") or {}
    if forensic.get("status") == "RED_FLAG":
        delta -= 3.0
        notes.append("-3.0 Forensic: liczne czerwone flagi bilansowe")

    base_score = float(candidate.get("score") or 0.0)
    adjusted = round(max(0.0, min(100.0, base_score + delta)), 2)
    updated = dict(candidate)
    updated["base_score"] = base_score
    updated["score_adjustments"] = notes
    updated["score"] = adjusted
    return updated


def select_top_candidates(
    candidates: list[dict[str, Any]],
    max_candidates: int = 5,
) -> list[dict[str, Any]]:
    """Select up to 3-5 top candidates with balanced GPW/USA and Value/Growth coverage."""
    if not candidates or max_candidates <= 0:
        return []

    by_score = sorted(candidates, key=lambda c: c["score"], reverse=True)
    selected: list[dict[str, Any]] = []
    chosen: set[str] = set()

    def pick_first(predicate) -> None:
        if len(selected) >= max_candidates:
            return
        for c in by_score:
            if c["ticker"] not in chosen and predicate(c):
                selected.append(c)
                chosen.add(c["ticker"])
                return

    # Ensure representation across (GPW/USA) x (Value/Growth) whenever available
    pick_first(lambda c: c["market_bucket"] == "GPW" and "Value" in c["matched_paths"])
    pick_first(lambda c: c["market_bucket"] == "GPW" and "Growth" in c["matched_paths"])
    pick_first(lambda c: c["market_bucket"] == "USA" and "Value" in c["matched_paths"])
    pick_first(lambda c: c["market_bucket"] == "USA" and "Growth" in c["matched_paths"])

    # Fill remaining slots by highest composite score
    for c in by_score:
        if len(selected) >= max_candidates:
            break
        if c["ticker"] not in chosen:
            selected.append(c)
            chosen.add(c["ticker"])

    selected.sort(key=lambda c: c["score"], reverse=True)
    return selected[:max_candidates]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Agent 1 Screener: GPW + NYSE/Nasdaq Value/Dividend & Growth + Enrichment (SQLite)"
    )
    parser.add_argument(
        "--max-candidates",
        type=int,
        default=5,
        help="Max candidates saved to SQLite `candidates` (default: 5)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Concurrent worker threads (default: 6)",
    )
    parser.add_argument(
        "--skip-dynamic-screen",
        action="store_true",
        help="Scan only watchlist + universe_seed.json (faster)",
    )
    parser.add_argument(
        "--skip-enrichment",
        action="store_true",
        help="Skip Smart Money / Revisions / Forensic enrichment step",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass daily SQLite price_cache",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Override path to komitet.db",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional JSON export path for candidates",
    )
    args = parser.parse_args()

    use_cache = not args.no_cache
    now_utc = datetime.now(timezone.utc)
    now_pl = now_utc.astimezone(WARSAW_TZ)
    today_str = now_pl.strftime("%Y-%m-%d")

    db.init_db(args.db)
    exclusions = load_json(ROOT_DIR / "config" / "exclusions.json")
    universe = load_json(ROOT_DIR / "config" / "universe_seed.json")

    watchlist_path = ROOT_DIR / "watchlist.json"
    watchlist_tickers: set[str] = set()
    scan_map: dict[str, tuple[str, str]] = {}

    if watchlist_path.exists():
        wl = load_json(watchlist_path)
        for item in wl.get("gpw", []):
            t = item["ticker"].upper()
            watchlist_tickers.add(t)
            scan_map.setdefault(t, ("GPW", "watchlist"))
        for item in wl.get("usa", []):
            t = item["ticker"].upper()
            watchlist_tickers.add(t)
            scan_map.setdefault(t, ("USA", "watchlist"))

    for group_key in ("gpw_wig20", "gpw_mwig40", "gpw_swig80", "gpw_other_liquid"):
        for t in universe.get(group_key, []):
            scan_map.setdefault(t.upper(), ("GPW", group_key))
    for group_key in ("us_value_dividend_seed", "us_growth_seed"):
        for t in universe.get(group_key, []):
            scan_map.setdefault(t.upper(), ("USA", group_key))

    # Inject tickers from SQLite `post_earnings_queue` that are due for re-evaluation today
    due_rechecks = earnings_guard.get_due_rechecks(as_of_str=today_str, db_path=args.db)
    due_recheck_map: dict[str, dict[str, Any]] = {}
    for item in due_rechecks:
        t = str(item["ticker"]).upper()
        due_recheck_map[t] = item
        m_bucket = "GPW" if str(item.get("market", "")).upper() == "GPW" or t.endswith(".WA") else "USA"
        scan_map.setdefault(t, (m_bucket, "post_earnings_queue"))

    if not args.skip_dynamic_screen:
        for t in fetch_dynamic_screener_tickers("GPW", max_count=80):
            scan_map.setdefault(t, ("GPW", "gpw_other_liquid"))
        for t in fetch_dynamic_screener_tickers("USA", max_count=80):
            scan_map.setdefault(t, ("USA", "us_dynamic"))

    all_tickers = list(scan_map.keys())
    logger.info(
        "Scanning %d tickers (GPW: %d, USA: %d; watchlist: %d; post-earnings due: %d; cache=%s) with %d workers...",
        len(all_tickers),
        sum(1 for _, (m, _) in scan_map.items() if m == "GPW"),
        sum(1 for _, (m, _) in scan_map.items() if m == "USA"),
        len(watchlist_tickers),
        len(due_recheck_map),
        use_cache,
        args.workers,
    )

    passed: list[dict[str, Any]] = []
    universe_snapshots: list[dict[str, Any]] = []
    excluded_china: list[dict[str, Any]] = []
    excluded_biotech: list[dict[str, Any]] = []
    fail_counts: dict[str, int] = {}
    errors = 0

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                evaluate_ticker,
                t,
                meta[0],
                meta[1],
                t in watchlist_tickers,
                exclusions,
                use_cache,
                args.db,
            ): t
            for t, meta in scan_map.items()
        }
        done_count = 0
        for fut in as_completed(futures):
            done_count += 1
            if done_count % 100 == 0:
                logger.info("Progress: %d / %d scanned (%d passed)...", done_count, len(all_tickers), len(passed))
            res = fut.result()
            if res.get("snapshot"):
                universe_snapshots.append(res["snapshot"])
            st = res["status"]
            if st == "pass":
                cand = res["candidate"]
                if cand["ticker"] in due_recheck_map:
                    cand["from_post_earnings_queue"] = True
                    cand["post_earnings_queue_entry"] = due_recheck_map[cand["ticker"]]
                else:
                    cand["from_post_earnings_queue"] = False
                passed.append(cand)
            elif st == "excluded_china_hk":
                excluded_china.append(
                    {"ticker": res["ticker"], "name": res.get("name"), "reason": res["reason"]}
                )
            elif st == "excluded_biotech":
                excluded_biotech.append(
                    {"ticker": res["ticker"], "name": res.get("name"), "reason": res["reason"]}
                )
            elif st == "error":
                errors += 1
            else:
                reason_key = str(res.get("reason", "other")).split(":")[0]
                fail_counts[reason_key] = fail_counts.get(reason_key, 0) + 1

    # Enrich top shortlist with Smart Money, Peer Comparison, Analyst Revisions, Forensic Check, Earnings Guard & History
    shortlist_size = max(10, args.max_candidates * 2)
    shortlist = select_top_candidates(passed, max_candidates=shortlist_size)
    shortlist_tickers = {c["ticker"] for c in shortlist}
    for c in passed:
        if c.get("from_post_earnings_queue") and c["ticker"] not in shortlist_tickers:
            shortlist.append(c)
            shortlist_tickers.add(c["ticker"])

    if shortlist and not args.skip_enrichment:
        logger.info(
            "Enriching top %d shortlisted candidates (Smart Money, Peers, Revisions, Forensic, Earnings Guard, History)...",
            len(shortlist),
        )
        has_gpw = any(c["market_bucket"] == "GPW" for c in shortlist)
        knf_registry = enrichment.fetch_knf_short_registry() if has_gpw else None

        enriched_shortlist: list[dict[str, Any]] = []
        for cand in shortlist:
            hist_ctx = history_manager.get_ticker_history_context(
                cand["ticker"],
                current_price=cand.get("price"),
                exclude_date=today_str,
                db_path=args.db,
            )
            enr = enrichment.enrich_candidate(
                cand,
                universe_snapshots=universe_snapshots,
                knf_registry=knf_registry,
                history_entry=hist_ctx,
            )
            enriched_shortlist.append(apply_enrichment_score_adjustments(enr))

        due_enriched = [c for c in enriched_shortlist if c.get("from_post_earnings_queue")]
        regular_enriched = [c for c in enriched_shortlist if not c.get("from_post_earnings_queue")]
        slots_left = max(0, args.max_candidates - len(due_enriched))
        top_candidates = due_enriched[: args.max_candidates] + select_top_candidates(
            regular_enriched, max_candidates=slots_left
        )
        top_candidates.sort(key=lambda c: c["score"], reverse=True)
    else:
        top_candidates = select_top_candidates(passed, max_candidates=args.max_candidates)

    db.save_candidates(top_candidates, run_date=today_str, db_path=args.db)

    audit_payload = {
        "generated_at_utc": now_utc.isoformat(),
        "generated_at_warsaw": now_pl.strftime("%Y-%m-%d %H:%M %Z"),
        "scanned_total": len(all_tickers),
        "peer_universe_snapshots": len(universe_snapshots),
        "post_earnings_due_tickers": list(due_recheck_map.keys()),
        "passed_total": len(passed),
        "passed_value": sum(1 for c in passed if "Value" in c["matched_paths"]),
        "passed_growth": sum(1 for c in passed if "Growth" in c["matched_paths"]),
        "shortlist_enriched": len(shortlist) if not args.skip_enrichment else 0,
        "selected_count": len(top_candidates),
        "selected_tickers": [
            {
                "ticker": c["ticker"],
                "market": c["market"],
                "path": c["path"],
                "score": c["score"],
                "forensic_status": (c.get("forensic_check") or {}).get("status"),
                "revisions_signal": (c.get("analyst_revisions") or {}).get("signal"),
                "earnings_guard": (c.get("earnings_guard") or {}).get("status"),
                "next_earnings_date": (c.get("earnings_guard") or {}).get("next_earnings_date"),
            }
            for c in top_candidates
        ],
        "excluded_china_hk_vie_count": len(excluded_china),
        "excluded_china_hk_vie_samples": excluded_china[:20],
        "excluded_early_biotech_count": len(excluded_biotech),
        "excluded_early_biotech_samples": excluded_biotech[:20],
        "filter_rejection_breakdown": fail_counts,
        "errors": errors,
    }
    db.set_cache(
        ticker="__SCREENER_AUDIT__",
        cache_type="screener_audit",
        source="screener",
        payload=audit_payload,
        date_str=today_str,
        db_path=args.db,
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(top_candidates, ensure_ascii=False, indent=2), encoding="utf-8")

    logger.info(
        "Done! Przeskanowano %d spółek | Passed: %d (Value: %d, Growth: %d) -> Selected: %d (SQLite `candidates`) | "
        "Peer snapshots: %d | Excluded China/HK/VIE: %d, Early Biotech: %d | Errors: %d | PROCESSED_COUNT=%d",
        len(all_tickers),
        len(passed),
        audit_payload["passed_value"],
        audit_payload["passed_growth"],
        len(top_candidates),
        len(universe_snapshots),
        len(excluded_china),
        len(excluded_biotech),
        errors,
        len(all_tickers),
    )
    for c in top_candidates:
        fc = (c.get("forensic_check") or {}).get("status", "-")
        rv = (c.get("analyst_revisions") or {}).get("signal", "-")
        eg = c.get("earnings_guard") or {}
        eg_lbl = f"HOLD({eg.get('business_days_until_earnings')}d)" if eg.get("guard_triggered") else (eg.get("next_earnings_date") or "-")
        logger.info(
            "  * %-8s | %-6s | %-12s | Price: %s %s (30d: %s%%) | Score: %s | Forensic: %s | Rev: %s | Earnings: %s",
            c["ticker"],
            c["market"],
            c["path"],
            c["price"],
            c.get("currency") or "",
            c["change_30d_pct"],
            c["score"],
            fc,
            rv,
            eg_lbl,
        )


if __name__ == "__main__":
    main()
