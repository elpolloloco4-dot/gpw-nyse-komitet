"""Enrichment module for the GPW + NYSE/Nasdaq investment committee.

Provides 4 institutional-grade data layers for shortlisted candidates:
1. Smart Money:
   - USA: SEC Form 4 insider buys/sales (via yfinance) + Short Interest (% float, days to cover).
   - GPW: KNF Short Selling Registry (RKS) with graceful fallback + ESPI art. 19 MAR RSS scan.
2. Peer Comparison:
   - Relative P/E, Forward P/E, Operating Margin, and Revenue Growth vs same-industry/sector peers
     collected during the universe scan (zero extra network calls).
3. Analyst Earnings Revisions:
   - 30-day EPS upward/downward revisions, EPS estimate trend (30d/60d), and analyst price targets.
4. Forensic Balance Sheet Checks ("Wykrywacz kłamstw" for Agent-Sceptyk):
   - Operating Cash Flow vs Net Income quality check.
   - Dividend safety via FCF Payout Ratio.
   - Share dilution (YoY diluted shares) & Stock-Based Compensation (SBC / OCF & Revenue).
   - Short-term debt maturity wall (<12 months) vs liquidity.
"""

from __future__ import annotations

import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any

import pandas as pd
import requests
import yfinance as yf

import earnings_guard

logger = logging.getLogger("enrichment")

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
}
KNF_RKS_URL = "https://rss.knf.gov.pl/RssOuterView/faces/hspsList.xhtml"


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        if pd.isna(val):
            return None
        return float(val)
    except (ValueError, TypeError):
        return None


def _df_row_values(df: pd.DataFrame | None, candidate_keys: tuple[str, ...]) -> list[float]:
    """Return non-NaN float values (most recent column first) for the first matching row key."""
    if df is None or df.empty:
        return []
    for key in candidate_keys:
        if key in df.index:
            series = df.loc[key]
            if isinstance(series, pd.DataFrame):
                series = series.iloc[0]
            vals: list[float] = []
            for v in series.values:
                fv = _safe_float(v)
                if fv is not None:
                    vals.append(fv)
            if vals:
                return vals
    return []


# ---------------------------------------------------------------------------
# 1. SMART MONEY: INSIDERS & SHORT INTEREST (USA + GPW)
# ---------------------------------------------------------------------------

def fetch_knf_short_registry(timeout: int = 5) -> dict[str, Any]:
    """Fetch active net short positions (>=0.5%) from KNF RKS (graceful fallback if unreachable)."""
    try:
        resp = requests.get(KNF_RKS_URL, headers=HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        html = resp.text
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.IGNORECASE | re.DOTALL)
        positions: list[dict[str, str]] = []
        for row_html in rows:
            cells = [
                re.sub(r"<[^>]+>", "", c).strip()
                for c in re.findall(r"<td[^>]*>(.*?)</td>", row_html, flags=re.IGNORECASE | re.DOTALL)
            ]
            if len(cells) >= 5 and any("%" in c or re.match(r"^\d+[.,]\d+$", c) for c in cells):
                positions.append(
                    {
                        "holder": cells[0],
                        "issuer": cells[1],
                        "isin": cells[2],
                        "net_short_pct": cells[3],
                        "position_date": cells[4],
                    }
                )
        return {
            "status": "ok",
            "source_url": KNF_RKS_URL,
            "positions": positions,
        }
    except Exception as exc:
        logger.info("KNF RKS direct fetch unavailable (%s) — will use RSS/browser fallback.", type(exc).__name__)
        return {
            "status": f"unreachable:{type(exc).__name__}",
            "source_url": KNF_RKS_URL,
            "positions": [],
        }


def _fetch_google_news_rss(query: str, max_items: int = 5, timeout: int = 8) -> list[dict[str, str]]:
    """Query Google News Polish RSS for ESPI art. 19 MAR or KNF RKS headlines."""
    encoded_q = urllib.parse.quote(query)
    url = f"https://news.google.com/rss/search?q={encoded_q}&hl=pl&gl=PL&ceid=PL:pl"
    items: list[dict[str, str]] = []
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=timeout)
        resp.raise_for_status()
        root = ET.fromstring(resp.content)
        for item in root.findall(".//item")[:max_items]:
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            pub_date = (item.findtext("pubDate") or "").strip()
            if title:
                items.append({"title": title, "url": link, "published": pub_date})
    except Exception as exc:
        logger.debug("Google News RSS lookup failed for %r: %s", query, exc)
    return items


GPW_COMMON_NAMES: dict[str, str] = {
    "ALR": "Alior Bank",
    "ASB": "ASBIS",
    "ABE": "Grupa AB",
    "ACP": "Asseco Poland",
    "ALE": "Allegro",
    "BDX": "Budimex",
    "BFT": "Benefit Systems",
    "CDR": "CD Projekt",
    "DNP": "Dino Polska",
    "DOM": "Dom Development",
    "DVL": "Develia",
    "GPW": "Giełda Papierów Wartościowych",
    "KGH": "KGHM",
    "KRU": "Kruk",
    "KTY": "Grupa Kęty",
    "LPP": "LPP",
    "MBK": "mBank",
    "MIL": "Bank Millennium",
    "MRB": "Mirbud",
    "PEO": "Bank Pekao",
    "PKN": "Orlen",
    "PKO": "PKO BP",
    "PZU": "PZU",
    "RBW": "Rainbow Tours",
    "SNT": "Synektik",
    "TXT": "Text",
    "VRC": "Vercom",
    "WAS": "Wasko",
    "XTB": "XTB",
    "ZAB": "Żabka",
}


def _clean_gpw_company_name(name: str, ticker: str) -> str:
    """Resolve readable Polish company name for Yahoo GPW placeholders like 'WAS C.XWAR PLN'."""
    base = ticker.upper().split(".")[0]
    if base in GPW_COMMON_NAMES:
        return GPW_COMMON_NAMES[base]
    cleaned = name.strip()
    if "C.XWAR" in cleaned.upper() or not cleaned:
        return base
    cleaned = re.sub(r"\b(S\.A\.|SA|Spółka Akcyjna)\b", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned or base


def fetch_gpw_smart_money(
    ticker: str,
    company_name: str,
    knf_registry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect GPW Smart Money signals: KNF RKS short positions + ESPI art. 19 MAR alerts."""
    search_name = _clean_gpw_company_name(company_name, ticker)
    base_ticker = ticker.upper().split(".")[0]

    matched_shorts: list[dict[str, str]] = []
    rks_status = "not_checked"
    if knf_registry is not None:
        rks_status = knf_registry.get("status", "unknown")
        for pos in knf_registry.get("positions", []):
            issuer_upper = pos.get("issuer", "").upper()
            if (len(search_name) >= 3 and search_name.upper() in issuer_upper) or base_ticker == issuer_upper:
                matched_shorts.append(pos)

    # Search ESPI art. 19 MAR insider transactions (require company name + GPW/ESPI context)
    mar_query = (
        f'"{search_name}" (ESPI OR GPW) '
        '("art. 19" OR "MAR" OR "nabycie akcji" OR "zbycie akcji" OR "transakcji na akcjach") when:90d'
    )
    raw_mar = _fetch_google_news_rss(mar_query, max_items=8)
    name_token = search_name.split()[0].lower()
    mar_alerts = [
        item for item in raw_mar
        if name_token in item["title"].lower()
        and any(kw in item["title"].lower() for kw in ("espi", "mar", "art. 19", "akcj", "zarząd", "naby", "zby", "transakc"))
    ][:5]

    # If direct KNF RKS failed, check recent news mentioning KNF short registry specifically for this issuer
    rks_news: list[dict[str, str]] = []
    if rks_status != "ok":
        rks_query = f'"{search_name}" ("Rejestr Krótkiej Sprzedaży" OR "krótka sprzedaż" OR "pozycja krótka" OR "shorty") KNF when:90d'
        raw_rks = _fetch_google_news_rss(rks_query, max_items=5)
        rks_news = [
            item for item in raw_rks
            if name_token in item["title"].lower()
        ][:3]

    flags: list[str] = []
    if matched_shorts:
        flags.append(f"knf_active_short_positions:{len(matched_shorts)}")
    if mar_alerts:
        flags.append(f"espi_mar19_mentions_90d:{len(mar_alerts)}")

    return {
        "market_type": "GPW",
        "company_search_name": search_name,
        "knf_rks_status": rks_status,
        "knf_rks_url": KNF_RKS_URL,
        "knf_active_shorts": matched_shorts,
        "knf_rks_news_90d": rks_news,
        "espi_mar19_alerts_90d": mar_alerts,
        "flags": flags,
        "verify_via_browser_hint": rks_status != "ok",
    }


def fetch_us_smart_money(tk: yf.Ticker, info: dict[str, Any]) -> dict[str, Any]:
    """Collect NYSE/Nasdaq Smart Money signals: Short Interest + 90-day SEC Form 4 insider activity."""
    short_pct_raw = _safe_float(info.get("shortPercentOfFloat"))
    short_pct_float = (
        round(short_pct_raw * 100.0, 2)
        if short_pct_raw is not None and short_pct_raw <= 1.5
        else (round(short_pct_raw, 2) if short_pct_raw is not None else None)
    )
    short_ratio = _safe_float(info.get("shortRatio"))
    held_insiders = _safe_float(info.get("heldPercentInsiders"))
    held_inst = _safe_float(info.get("heldPercentInstitutions"))

    buy_count = 0
    buy_value_usd = 0.0
    sale_count = 0
    sale_value_usd = 0.0
    notable_txns: list[dict[str, Any]] = []

    cutoff = datetime.now(timezone.utc) - timedelta(days=90)
    try:
        df = tk.insider_transactions
        if df is not None and not df.empty:
            for _, row in df.iterrows():
                dt_raw = row.get("Start Date")
                dt_parsed: datetime | None = None
                if dt_raw is not None and not pd.isna(dt_raw):
                    try:
                        ts = pd.Timestamp(dt_raw)
                        dt_parsed = ts.to_pydatetime()
                        if dt_parsed.tzinfo is None:
                            dt_parsed = dt_parsed.replace(tzinfo=timezone.utc)
                    except Exception:
                        dt_parsed = None

                if dt_parsed is not None and dt_parsed < cutoff:
                    continue

                text_blob = f"{row.get('Text', '')} {row.get('Transaction', '')}".lower()
                val = _safe_float(row.get("Value")) or 0.0
                shares = _safe_float(row.get("Shares")) or 0.0
                insider = str(row.get("Insider") or "").strip()
                position = str(row.get("Position") or "").strip()

                txn_kind = None
                if "sale" in text_blob or "sold" in text_blob:
                    txn_kind = "Sale"
                    sale_count += 1
                    sale_value_usd += max(0.0, val)
                elif "purchase" in text_blob or "buy" in text_blob:
                    txn_kind = "Purchase"
                    buy_count += 1
                    buy_value_usd += max(0.0, val)

                if txn_kind and val > 0 and len(notable_txns) < 5:
                    notable_txns.append(
                        {
                            "date": dt_parsed.strftime("%Y-%m-%d") if dt_parsed else None,
                            "insider": insider,
                            "position": position,
                            "type": txn_kind,
                            "shares": int(shares),
                            "value_usd": round(val, 0),
                        }
                    )
    except Exception as exc:
        logger.debug("Insider transactions fetch failed: %s", exc)

    flags: list[str] = []
    bonus_points = 0.0
    if short_pct_float is not None and short_pct_float >= 10.0:
        flags.append(f"high_short_interest:{short_pct_float:.1f}%")
    if sale_value_usd >= 2_000_000 and sale_value_usd > buy_value_usd * 2:
        flags.append(f"heavy_insider_selling_90d:${sale_value_usd / 1_000_000:.2f}M")
    if buy_count >= 1 and buy_value_usd >= 250_000 and buy_value_usd >= sale_value_usd:
        flags.append(f"insider_buying_90d:${buy_value_usd / 1_000_000:.2f}M")
        bonus_points += 4.0
    if short_pct_float is not None and short_pct_float <= 2.0:
        bonus_points += 1.0

    return {
        "market_type": "USA",
        "short_percent_of_float": short_pct_float,
        "short_ratio_days": round(short_ratio, 2) if short_ratio is not None else None,
        "held_percent_insiders": round(held_insiders * 100.0, 2) if held_insiders is not None else None,
        "held_percent_institutions": round(held_inst * 100.0, 2) if held_inst is not None else None,
        "insider_buys_90d_count": buy_count,
        "insider_buys_90d_usd": round(buy_value_usd, 0),
        "insider_sales_90d_count": sale_count,
        "insider_sales_90d_usd": round(sale_value_usd, 0),
        "notable_transactions_90d": notable_txns,
        "flags": flags,
        "bonus_score_delta": bonus_points,
    }


# ---------------------------------------------------------------------------
# 2. PEER COMPARISON (RELATIVE VALUATION)
# ---------------------------------------------------------------------------

def build_peer_comparison(
    candidate: dict[str, Any],
    universe_snapshots: list[dict[str, Any]],
    max_peers: int = 3,
) -> dict[str, Any]:
    """Compare candidate against same-industry (or same-sector) peers from the scanned universe."""
    ticker = candidate["ticker"]
    market_bucket = candidate.get("market_bucket")
    industry = candidate.get("industry")
    sector = candidate.get("sector")

    # Prefer same market + same industry; fallback to same market + same sector
    same_industry = [
        r for r in universe_snapshots
        if r["ticker"] != ticker
        and r.get("market_bucket") == market_bucket
        and industry
        and r.get("industry") == industry
    ]
    scope = f"industry:{industry}"
    peer_pool = same_industry
    if len(peer_pool) < 2 and sector:
        peer_pool = [
            r for r in universe_snapshots
            if r["ticker"] != ticker
            and r.get("market_bucket") == market_bucket
            and r.get("sector") == sector
        ]
        scope = f"sector:{sector}"

    if not peer_pool:
        return {"scope": "unavailable", "peer_count": 0, "closest_peers": [], "summary": "Brak porównywalnej grupy w skanowanym uniwersum."}

    pe_vals = [r["pe_trailing"] for r in peer_pool if r.get("pe_trailing") and 0 < r["pe_trailing"] < 150]
    fwd_pe_vals = [r["pe_forward"] for r in peer_pool if r.get("pe_forward") and 0 < r["pe_forward"] < 150]
    margin_vals = [r["operating_margin_pct"] for r in peer_pool if r.get("operating_margin_pct") is not None]
    rev_vals = [r["revenue_growth_yoy_pct"] for r in peer_pool if r.get("revenue_growth_yoy_pct") is not None]

    med_pe = round(median(pe_vals), 2) if pe_vals else None
    med_fwd_pe = round(median(fwd_pe_vals), 2) if fwd_pe_vals else None
    med_margin = round(median(margin_vals), 1) if margin_vals else None
    med_rev = round(median(rev_vals), 1) if rev_vals else None

    cand_pe = candidate.get("pe_trailing")
    cand_fwd_pe = candidate.get("pe_forward")
    cand_margin = candidate.get("operating_margin_pct")

    pe_vs_peers_pct = (
        round(((cand_pe - med_pe) / med_pe) * 100.0, 1)
        if cand_pe and med_pe and med_pe > 0
        else None
    )
    fwd_pe_vs_peers_pct = (
        round(((cand_fwd_pe - med_fwd_pe) / med_fwd_pe) * 100.0, 1)
        if cand_fwd_pe and med_fwd_pe and med_fwd_pe > 0
        else None
    )
    margin_spread_pp = (
        round(cand_margin - med_margin, 1)
        if cand_margin is not None and med_margin is not None
        else None
    )

    # Pick closest peers by market cap proximity
    cand_mcap = candidate.get("market_cap_mln") or 0
    closest = sorted(
        peer_pool,
        key=lambda r: abs((r.get("market_cap_mln") or 0) - cand_mcap),
    )[:max_peers]

    closest_summary = [
        {
            "ticker": p["ticker"],
            "name": p.get("name"),
            "pe_trailing": p.get("pe_trailing"),
            "pe_forward": p.get("pe_forward"),
            "operating_margin_pct": p.get("operating_margin_pct"),
            "revenue_growth_yoy_pct": p.get("revenue_growth_yoy_pct"),
        }
        for p in closest
    ]

    notes: list[str] = []
    if pe_vs_peers_pct is not None:
        direction = "dyskonto" if pe_vs_peers_pct < 0 else "premia"
        notes.append(f"P/E {pe_vs_peers_pct:+.1f}% ({direction} vs mediana {med_pe}x)")
    if margin_spread_pp is not None:
        notes.append(f"marża operacyjna {margin_spread_pp:+.1f} pp vs mediana {med_margin}%")

    return {
        "scope": scope,
        "peer_count": len(peer_pool),
        "peer_median_pe_trailing": med_pe,
        "peer_median_pe_forward": med_fwd_pe,
        "peer_median_operating_margin_pct": med_margin,
        "peer_median_revenue_growth_pct": med_rev,
        "pe_vs_peers_pct": pe_vs_peers_pct,
        "fwd_pe_vs_peers_pct": fwd_pe_vs_peers_pct,
        "operating_margin_spread_pp": margin_spread_pp,
        "closest_peers": closest_summary,
        "summary": "; ".join(notes) if notes else "Brak wystarczających danych porównawczych.",
    }


# ---------------------------------------------------------------------------
# 3. ANALYST EARNINGS REVISIONS & PRICE TARGETS
# ---------------------------------------------------------------------------

def fetch_analyst_revisions(tk: yf.Ticker, current_price: float) -> dict[str, Any]:
    """Extract 30d/60d EPS revisions, EPS estimate trend, and consensus price targets."""
    rev_0q_up = rev_0q_down = rev_0y_up = rev_0y_down = None
    eps_0y_30d_chg_pct = eps_0y_60d_chg_pct = None
    target_mean = target_median = target_low = target_high = upside_pct = None

    try:
        revs = tk.eps_revisions
        if revs is not None and not revs.empty:
            if "0q" in revs.index:
                rev_0q_up = _safe_float(revs.loc["0q"].get("upLast30days"))
                rev_0q_down = _safe_float(revs.loc["0q"].get("downLast30days"))
            if "0y" in revs.index:
                rev_0y_up = _safe_float(revs.loc["0y"].get("upLast30days"))
                rev_0y_down = _safe_float(revs.loc["0y"].get("downLast30days"))
    except Exception as exc:
        logger.debug("eps_revisions failed: %s", exc)

    try:
        trend = tk.eps_trend
        if trend is not None and not trend.empty and "0y" in trend.index:
            row = trend.loc["0y"]
            curr = _safe_float(row.get("current"))
            ago30 = _safe_float(row.get("30daysAgo"))
            ago60 = _safe_float(row.get("60daysAgo"))
            if curr is not None and ago30 and ago30 > 0:
                eps_0y_30d_chg_pct = round(((curr - ago30) / abs(ago30)) * 100.0, 2)
            if curr is not None and ago60 and ago60 > 0:
                eps_0y_60d_chg_pct = round(((curr - ago60) / abs(ago60)) * 100.0, 2)
    except Exception as exc:
        logger.debug("eps_trend failed: %s", exc)

    try:
        targets = tk.analyst_price_targets
        if isinstance(targets, dict):
            target_mean = _safe_float(targets.get("mean"))
            target_median = _safe_float(targets.get("median"))
            target_low = _safe_float(targets.get("low"))
            target_high = _safe_float(targets.get("high"))
            if target_mean is not None and current_price > 0:
                upside_pct = round(((target_mean - current_price) / current_price) * 100.0, 1)
    except Exception as exc:
        logger.debug("analyst_price_targets failed: %s", exc)

    up_total = int((rev_0y_up or 0) + (rev_0q_up or 0))
    down_total = int((rev_0y_down or 0) + (rev_0q_down or 0))
    if up_total == 0 and down_total == 0 and eps_0y_30d_chg_pct is None:
        signal = "unavailable"
    elif up_total > down_total * 1.5 or (eps_0y_30d_chg_pct is not None and eps_0y_30d_chg_pct >= 2.0):
        signal = "positive_revisions"
    elif down_total > up_total * 1.5 or (eps_0y_30d_chg_pct is not None and eps_0y_30d_chg_pct <= -2.0):
        signal = "negative_revisions"
    else:
        signal = "mixed"

    return {
        "signal": signal,
        "eps_0q_up_30d": int(rev_0q_up) if rev_0q_up is not None else None,
        "eps_0q_down_30d": int(rev_0q_down) if rev_0q_down is not None else None,
        "eps_0y_up_30d": int(rev_0y_up) if rev_0y_up is not None else None,
        "eps_0y_down_30d": int(rev_0y_down) if rev_0y_down is not None else None,
        "eps_0y_trend_30d_pct": eps_0y_30d_chg_pct,
        "eps_0y_trend_60d_pct": eps_0y_60d_chg_pct,
        "target_mean": round(target_mean, 2) if target_mean is not None else None,
        "target_median": round(target_median, 2) if target_median is not None else None,
        "target_low": round(target_low, 2) if target_low is not None else None,
        "target_high": round(target_high, 2) if target_high is not None else None,
        "upside_to_target_mean_pct": upside_pct,
    }


# ---------------------------------------------------------------------------
# 4. FORENSIC BALANCE SHEET CHECK ("WYKRYWACZ KŁAMSTW" DLA SCEPTYKA)
# ---------------------------------------------------------------------------

def compute_forensic_checks(
    tk: yf.Ticker,
    info: dict[str, Any],
    cashflow: pd.DataFrame | None = None,
    balance_sheet: pd.DataFrame | None = None,
    income_stmt: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Run 4 automated forensic accounting checks on cashflow, balance sheet, and income stmt."""
    try:
        cf = cashflow if cashflow is not None else tk.cashflow
    except Exception:
        cf = None
    try:
        bs = balance_sheet if balance_sheet is not None else tk.balance_sheet
    except Exception:
        bs = None
    try:
        inc = income_stmt if income_stmt is not None else tk.income_stmt
    except Exception:
        inc = None

    red_flags: list[str] = []

    # Check 1: Cash vs Paper Profit (OCF vs Net Income)
    ocf_vals = _df_row_values(cf, ("Operating Cash Flow", "Cash Flow From Continuing Operating Activities"))
    ni_vals = _df_row_values(
        inc,
        ("Net Income", "Net Income Common Stockholders", "Net Income From Continuing Operation Net Minority Interest"),
    )
    ocf_latest = ocf_vals[0] if ocf_vals else _safe_float(info.get("operatingCashflow"))
    ni_latest = ni_vals[0] if ni_vals else _safe_float(info.get("netIncomeToCommon"))
    ocf_to_ni = (
        round(ocf_latest / ni_latest, 2)
        if ocf_latest is not None and ni_latest is not None and ni_latest > 0
        else None
    )
    ni_up_ocf_down = False
    if len(ocf_vals) >= 2 and len(ni_vals) >= 2:
        if ni_vals[0] > ni_vals[1] and ocf_vals[0] < ocf_vals[1] * 0.9:
            ni_up_ocf_down = True
            red_flags.append("earnings_quality: zysk netto rośnie r/r, ale Operating Cash Flow spada (>10%)")
    if ocf_to_ni is not None and ocf_to_ni < 0.7:
        red_flags.append(f"earnings_quality: niska konwersja zysku na gotówkę (OCF/NetIncome = {ocf_to_ni:.2f}x)")

    # Check 2: Dividend Safety (FCF Payout Ratio)
    fcf_vals = _df_row_values(cf, ("Free Cash Flow",))
    div_vals = _df_row_values(cf, ("Cash Dividends Paid", "Common Stock Dividend Paid"))
    fcf_latest = fcf_vals[0] if fcf_vals else _safe_float(info.get("freeCashflow"))
    div_paid = abs(div_vals[0]) if div_vals else 0.0
    fcf_payout_pct: float | None = None
    if div_paid > 0:
        if fcf_latest is not None and fcf_latest > 0:
            fcf_payout_pct = round((div_paid / fcf_latest) * 100.0, 1)
            if fcf_payout_pct > 85.0:
                red_flags.append(f"dividend_safety: FCF Payout Ratio wysoki ({fcf_payout_pct:.1f}% > 85%)")
        elif fcf_latest is not None and fcf_latest <= 0:
            fcf_payout_pct = 999.0
            red_flags.append("dividend_safety: dywidenda wypłacana przy ujemnym Free Cash Flow (ryzyko długu)")

    # Check 3: Dilution & Stock-Based Compensation (SBC)
    shares_vals = _df_row_values(inc, ("Diluted Average Shares", "Basic Average Shares"))
    if len(shares_vals) < 2:
        shares_vals = _df_row_values(bs, ("Ordinary Shares Number", "Share Issued"))
    share_dilution_yoy_pct: float | None = None
    if len(shares_vals) >= 2 and shares_vals[1] > 0:
        share_dilution_yoy_pct = round(((shares_vals[0] - shares_vals[1]) / shares_vals[1]) * 100.0, 2)
        if share_dilution_yoy_pct > 2.5:
            red_flags.append(f"dilution: liczba akcji wzrosła o +{share_dilution_yoy_pct:.1f}% r/r")

    sbc_vals = _df_row_values(cf, ("Stock Based Compensation",))
    sbc_latest = sbc_vals[0] if sbc_vals else None
    sbc_to_ocf_pct: float | None = None
    sbc_to_rev_pct: float | None = None
    total_rev = _safe_float(info.get("totalRevenue"))
    if sbc_latest is not None and sbc_latest > 0:
        if ocf_latest and ocf_latest > 0:
            sbc_to_ocf_pct = round((sbc_latest / ocf_latest) * 100.0, 1)
            if sbc_to_ocf_pct > 25.0:
                red_flags.append(f"sbc_drag: Stock-Based Compensation pochłania {sbc_to_ocf_pct:.1f}% OCF")
        if total_rev and total_rev > 0:
            sbc_to_rev_pct = round((sbc_latest / total_rev) * 100.0, 1)

    # Check 4: Short-Term Debt Maturity Wall (<12 months)
    curr_debt_vals = _df_row_values(bs, ("Current Debt And Capital Lease Obligation", "Current Debt"))
    total_debt_vals = _df_row_values(bs, ("Total Debt",))
    cash_vals = _df_row_values(bs, ("Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"))

    curr_debt = curr_debt_vals[0] if curr_debt_vals else None
    total_debt = total_debt_vals[0] if total_debt_vals else _safe_float(info.get("totalDebt"))
    cash_equiv = cash_vals[0] if cash_vals else _safe_float(info.get("totalCash"))

    curr_debt_to_cash: float | None = None
    curr_debt_share_pct: float | None = None
    if curr_debt is not None and curr_debt > 0:
        if cash_equiv is not None and cash_equiv > 0:
            curr_debt_to_cash = round(curr_debt / cash_equiv, 2)
        if total_debt and total_debt > 0:
            curr_debt_share_pct = round((curr_debt / total_debt) * 100.0, 1)

        liquidity_buffer = (cash_equiv or 0.0) + max(0.0, (fcf_latest or 0.0) * 0.5)
        if curr_debt > liquidity_buffer and liquidity_buffer > 0:
            red_flags.append(
                f"debt_maturity_12m: dług krótkoterminowy ({curr_debt / 1e6:.0f} mln) przekracza gotówkę + 0.5x FCF"
            )
        elif curr_debt_to_cash is not None and curr_debt_to_cash > 1.2:
            red_flags.append(
                f"debt_maturity_12m: dług do spłaty <12m stanowi {curr_debt_to_cash:.2f}x gotówki"
            )

    status = "RED_FLAG" if len(red_flags) >= 2 else ("WATCH" if len(red_flags) == 1 else "CLEAN")
    return {
        "status": status,
        "ocf_to_net_income_ratio": ocf_to_ni,
        "ni_growing_while_ocf_falling": ni_up_ocf_down,
        "fcf_payout_ratio_pct": fcf_payout_pct,
        "share_dilution_yoy_pct": share_dilution_yoy_pct,
        "sbc_to_ocf_pct": sbc_to_ocf_pct,
        "sbc_to_revenue_pct": sbc_to_rev_pct,
        "current_debt_mln": round(curr_debt / 1e6, 1) if curr_debt is not None else None,
        "cash_and_st_inv_mln": round(cash_equiv / 1e6, 1) if cash_equiv is not None else None,
        "current_debt_to_cash_ratio": curr_debt_to_cash,
        "current_debt_share_of_total_pct": curr_debt_share_pct,
        "red_flags": red_flags,
    }


def enrich_candidate(
    candidate: dict[str, Any],
    universe_snapshots: list[dict[str, Any]],
    knf_registry: dict[str, Any] | None = None,
    history_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach Smart Money, Peer Comparison, Analyst Revisions, Forensic Checks, and History."""
    ticker = candidate["ticker"]
    tk = yf.Ticker(ticker)
    try:
        info = tk.info or {}
    except Exception:
        info = {}

    if candidate.get("market_bucket") == "GPW":
        smart_money = fetch_gpw_smart_money(ticker, candidate.get("name", ticker), knf_registry=knf_registry)
    else:
        smart_money = fetch_us_smart_money(tk, info)

    peers = build_peer_comparison(candidate, universe_snapshots)
    revisions = fetch_analyst_revisions(tk, float(candidate.get("price") or 0))
    forensic = compute_forensic_checks(tk, info)
    eg_info = earnings_guard.evaluate_earnings_guard(tk, info=info)

    enriched = dict(candidate)
    enriched["smart_money"] = smart_money
    enriched["peer_comparison"] = peers
    enriched["analyst_revisions"] = revisions
    enriched["forensic_check"] = forensic
    enriched["earnings_guard"] = eg_info
    enriched["committee_history"] = history_entry
    return enriched
