"""Quantitative Options Decision Intelligence, risk gating, ranking, and 3-group reconciliation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from .engine import IST
from .options_discovery import ExpertOptionCall
from .options_store import ExpertPerformanceRow, OptionsIntelStore
from .options_upstox import (
    NiftyMarketSnapshot,
    OptionContractSnapshot,
    UpstoxOptionsClient,
    roundtrip_option_charges_inr,
)

CAPITAL_INR = 100_000.0
MAX_PLANNED_RISK_INR = 500.0
MAX_DAILY_LOSS_INR = 1_000.0
SL_SLIPPAGE_PTS = 0.50


@dataclass(frozen=True)
class RegimeAssessment:
    regime: str  # TRENDING_UP, TRENDING_DOWN, RANGE_BOUND, HIGH_VOLATILITY, EVENT_OR_GAP_SHOCK, UNKNOWN
    directional_bias: str  # BULLISH, BEARISH, NEUTRAL
    futures_buildup: str
    oi_skew_label: str
    iv_vs_rv: float | None
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class EvaluatedOptionCandidate:
    call: ExpertOptionCall
    scope: str  # NIFTY_ELIGIBLE or RESEARCH_ONLY
    action_verdict: str  # BUY_CE, BUY_PE, WATCH_ONLY, AVOID, RESEARCH_ONLY, DATA_BLOCKED
    quant_filter_status: str  # QUALIFIED, RISK_GATE_WATCH_ONLY, REJECTED_BY_QUANT, RESEARCH_ONLY, DATA_BLOCKED
    quant_regime: str
    quant_score: float
    lot_size: int
    live_ask: float | None
    spread_pct: float | None
    delta: float | None
    iv: float | None
    dte: int
    planned_risk_inr: float
    max_possible_loss_inr: float
    filter_reasons: tuple[str, ...]
    expert_reliability: str


def _futures_buildup(snap: NiftyMarketSnapshot) -> str:
    if snap.fut_price_chg_pct is None or snap.fut_oi is None or snap.fut_open_oi is None:
        return "FUTURES_UNAVAILABLE"
    up_p = snap.fut_price_chg_pct > 0.10
    down_p = snap.fut_price_chg_pct < -0.10
    oi_up = snap.fut_oi >= snap.fut_open_oi
    if up_p and oi_up:
        return "LONG_BUILDUP"
    if down_p and oi_up:
        return "SHORT_BUILDUP"
    if up_p and not oi_up:
        return "SHORT_COVERING"
    if down_p and not oi_up:
        return "LONG_UNWINDING"
    return "NEUTRAL_OI"


def _oi_skew_label(snap: NiftyMarketSnapshot) -> str:
    """Near-ATM change-in-OI balance across +/- 5 strikes from spot."""
    if not snap.chains:
        return "OI_UNAVAILABLE"
    exp = min(snap.chains)
    rows = snap.chains[exp]
    ce_chg = sum((r.oi - r.prev_oi) for r in rows if r.opt_type == "CE" and abs(r.strike - snap.spot_price) <= 300)
    pe_chg = sum((r.oi - r.prev_oi) for r in rows if r.opt_type == "PE" and abs(r.strike - snap.spot_price) <= 300)
    if pe_chg > ce_chg * 1.15 and pe_chg > 0:
        return "PUT_WRITING_SUPPORT"
    if ce_chg > pe_chg * 1.15 and ce_chg > 0:
        return "CALL_WRITING_RESISTANCE"
    return "BALANCED_OI"


def classify_market_regime(snap: NiftyMarketSnapshot) -> RegimeAssessment:
    """Classify NIFTY derivatives regime strictly without opening-range breakout logic."""
    if not snap.data_fresh:
        return RegimeAssessment("UNKNOWN", "NEUTRAL", "UNKNOWN", "UNKNOWN", None, (snap.stale_reason or "STALE_DATA",))

    reasons: list[str] = []
    buildup = _futures_buildup(snap)
    oi_skew = _oi_skew_label(snap)

    # Compute ATM average IV vs 20d realized volatility
    atm_ivs: list[float] = []
    if snap.chains:
        first_chain = snap.chains[min(snap.chains)]
        if first_chain:
            nearest_k = min({r.strike for r in first_chain}, key=lambda k: abs(k - snap.spot_price))
            atm_ivs = [r.iv for r in first_chain if r.strike == nearest_k and r.iv > 0]
    atm_iv = sum(atm_ivs) / len(atm_ivs) if atm_ivs else None
    iv_vs_rv = (atm_iv / snap.rv20_pct) if (atm_iv and snap.rv20_pct > 0) else None

    gap_pct = abs((snap.spot_open - snap.prev_close) / snap.prev_close * 100.0) if snap.prev_close > 0 else 0.0
    if snap.vix > 22.0 or snap.vix_chg_pct > 15.0:
        reasons.append(f"VIX elevated ({snap.vix:.2f}, {snap.vix_chg_pct:+.1f}%)")
        return RegimeAssessment("HIGH_VOLATILITY", "NEUTRAL", buildup, oi_skew, iv_vs_rv, tuple(reasons))

    if gap_pct > max(1.5, 2.0 * snap.atr20_pct):
        reasons.append(f"Abnormal opening gap ({gap_pct:.2f}% vs 20d ATR {snap.atr20_pct:.2f}%)")
        return RegimeAssessment("EVENT_OR_GAP_SHOCK", "NEUTRAL", buildup, oi_skew, iv_vs_rv, tuple(reasons))

    fut_above_vwap = (snap.fut_ltp > snap.fut_vwap) if (snap.fut_ltp and snap.fut_vwap) else None
    bull_trend = snap.spot_price > snap.ema20 > snap.ema50 and snap.spot_price >= snap.prev_close
    bear_trend = snap.spot_price < snap.ema20 < snap.ema50 and snap.spot_price <= snap.prev_close

    if bull_trend and (fut_above_vwap is None or fut_above_vwap):
        reasons.append(f"Spot {snap.spot_price:,.0f} > EMA20 {snap.ema20:,.0f} > EMA50 {snap.ema50:,.0f}")
        reasons.append(f"Futures {buildup}, OI {oi_skew}")
        return RegimeAssessment("TRENDING_UP", "BULLISH", buildup, oi_skew, iv_vs_rv, tuple(reasons))

    if bear_trend and (fut_above_vwap is None or not fut_above_vwap):
        reasons.append(f"Spot {snap.spot_price:,.0f} < EMA20 {snap.ema20:,.0f} < EMA50 {snap.ema50:,.0f}")
        reasons.append(f"Futures {buildup}, OI {oi_skew}")
        return RegimeAssessment("TRENDING_DOWN", "BEARISH", buildup, oi_skew, iv_vs_rv, tuple(reasons))

    reasons.append(f"Mixed/range structure vs EMA20 {snap.ema20:,.0f} & Futures {buildup}")
    bias = "BULLISH" if fut_above_vwap and oi_skew == "PUT_WRITING_SUPPORT" else (
        "BEARISH" if fut_above_vwap is False and oi_skew == "CALL_WRITING_RESISTANCE" else "NEUTRAL"
    )
    return RegimeAssessment("RANGE_BOUND", bias, buildup, oi_skew, iv_vs_rv, tuple(reasons))


def _find_contract(
    snap: NiftyMarketSnapshot, expiry: date, strike: float, opt_type: str
) -> OptionContractSnapshot | None:
    rows = snap.chains.get(expiry, [])
    return next((r for r in rows if abs(r.strike - strike) < 1e-6 and r.opt_type == opt_type), None)


def _score_contract(
    contract: OptionContractSnapshot | None,
    opt_type: str,
    dte: int,
    regime: RegimeAssessment,
    rv20_pct: float,
    entry_ref: float,
    target: float,
    stop_loss: float,
) -> tuple[float, list[str], bool]:
    """Deterministic multi-factor quantitative score (0-100) and pass/fail flags."""
    score = 0.0
    reasons: list[str] = []

    if regime.regime in {"HIGH_VOLATILITY", "EVENT_OR_GAP_SHOCK", "UNKNOWN"}:
        reasons.append(f"REGIME_BLOCK:{regime.regime}")
        return 0.0, reasons, False

    if (opt_type == "CE" and regime.directional_bias == "BULLISH") or (
        opt_type == "PE" and regime.directional_bias == "BEARISH"
    ):
        score += 30.0
    elif regime.directional_bias == "NEUTRAL":
        score += 10.0
        reasons.append("WEAK_REGIME_ALIGNMENT")
    else:
        reasons.append(f"COUNTER_REGIME:{opt_type}_vs_{regime.directional_bias}")

    # Futures & OI skew confirmation (20 pts)
    if opt_type == "CE" and regime.oi_skew_label == "PUT_WRITING_SUPPORT":
        score += 10.0
    elif opt_type == "PE" and regime.oi_skew_label == "CALL_WRITING_RESISTANCE":
        score += 10.0
    if (opt_type == "CE" and regime.futures_buildup in {"LONG_BUILDUP", "SHORT_COVERING"}) or (
        opt_type == "PE" and regime.futures_buildup in {"SHORT_BUILDUP", "LONG_UNWINDING"}
    ):
        score += 10.0

    # DTE check (15 pts; exclude expiry-day)
    if dte <= 0:
        reasons.append("EXPIRY_DAY_EXCLUDED")
    elif 3 <= dte <= 10:
        score += 15.0
    else:
        score += 7.0
        reasons.append(f"DTE_OUTSIDE_3_10:{dte}d")

    if contract is None:
        reasons.append("CONTRACT_NOT_IN_UPSTOX_CHAIN")
        return round(score, 1), reasons, False

    # Greeks & IV valuation (20 pts)
    abs_delta = abs(contract.delta)
    if 0.45 <= abs_delta <= 0.65:
        score += 10.0
    elif 0.30 <= abs_delta < 0.45 or 0.65 < abs_delta <= 0.75:
        score += 5.0
        reasons.append(f"DELTA_SUBOPTIMAL:{contract.delta:+.2f}")
    else:
        reasons.append(f"DELTA_OUT_OF_BAND:{contract.delta:+.2f}")

    iv_ratio = (contract.iv / rv20_pct) if (contract.iv > 0 and rv20_pct > 0) else None
    if iv_ratio is not None:
        if iv_ratio <= 1.2:
            score += 10.0
        elif iv_ratio <= 1.5:
            score += 5.0
        else:
            reasons.append(f"IV_EXPENSIVE:{iv_ratio:.2f}x_RV")

    # Execution microstructure: spread, volume, OI (15 pts)
    spr = contract.spread_pct
    if spr is None:
        reasons.append("NO_BID_ASK_DEPTH")
    elif spr <= 1.0:
        score += 10.0
    else:
        reasons.append(f"WIDE_SPREAD:{spr:.2f}%")

    if contract.volume >= 50_000 and contract.oi >= 100_000:
        score += 5.0
    else:
        reasons.append(f"THIN_LIQUIDITY:vol={contract.volume}")

    # Economic payoff net of friction
    risk_pts = entry_ref - stop_loss
    reward_pts = target - entry_ref
    if risk_pts <= 0 or reward_pts <= 0 or (reward_pts / risk_pts) < 1.3:
        reasons.append("WEAK_REWARD_RISK")

    hard_rejects = {
        "EXPIRY_DAY_EXCLUDED",
        "CONTRACT_NOT_IN_UPSTOX_CHAIN",
        "NO_BID_ASK_DEPTH",
        "WEAK_REWARD_RISK",
    }
    passed = (
        score >= 55.0
        and not any(r in hard_rejects for r in reasons)
        and not any(r.startswith(("COUNTER_REGIME", "WIDE_SPREAD", "REGIME_BLOCK")) for r in reasons)
    )
    return round(min(100.0, score), 1), reasons, passed


def evaluate_expert_call(
    call: ExpertOptionCall,
    snap: NiftyMarketSnapshot | None,
    regime: RegimeAssessment,
    remaining_daily_budget_inr: float,
    reliability_map: dict[str, ExpertPerformanceRow],
    today: date,
) -> EvaluatedOptionCandidate:
    """Independently score an expert call using Upstox live chain & hard risk budget."""
    rel = reliability_map.get(call.expert)
    rel_text = rel.reliability_label if rel else "UNESTABLISHED (0/5 sample)"
    dte = (call.expiry - today).days

    if call.underlying != "NIFTY":
        # Requirement 13: record non-NIFTY for research only
        return EvaluatedOptionCandidate(
            call=call,
            scope="RESEARCH_ONLY",
            action_verdict="RESEARCH_ONLY",
            quant_filter_status="RESEARCH_ONLY",
            quant_regime=regime.regime if snap else "N/A",
            quant_score=0.0,
            lot_size=0,
            live_ask=None,
            spread_pct=None,
            delta=None,
            iv=None,
            dte=dte,
            planned_risk_inr=0.0,
            max_possible_loss_inr=0.0,
            filter_reasons=("NON_NIFTY_RESEARCH_ONLY",),
            expert_reliability=rel_text,
        )

    if snap is None or not snap.data_fresh:
        lot = snap.fut_lot_size if snap else 65
        chg = roundtrip_option_charges_inr(call.entry_price, max(0.05, call.stop_loss - SL_SLIPPAGE_PTS), lot)
        planned_risk = (call.entry_price - call.stop_loss + SL_SLIPPAGE_PTS) * lot + chg
        max_loss = call.entry_price * lot + roundtrip_option_charges_inr(call.entry_price, 0.05, lot)
        return EvaluatedOptionCandidate(
            call=call,
            scope="NIFTY_ELIGIBLE",
            action_verdict="DATA_BLOCKED",
            quant_filter_status="DATA_BLOCKED",
            quant_regime=regime.regime,
            quant_score=0.0,
            lot_size=lot,
            live_ask=None,
            spread_pct=None,
            delta=None,
            iv=None,
            dte=dte,
            planned_risk_inr=round(planned_risk, 2),
            max_possible_loss_inr=round(max_loss, 2),
            filter_reasons=(regime.reasons[0] if regime.reasons else "UPSTOX_DATA_UNAVAILABLE",),
            expert_reliability=rel_text,
        )

    contract = _find_contract(snap, call.expiry, call.strike, call.opt_type)
    lot = contract.lot_size if contract else snap.fut_lot_size
    entry_ref = max(call.entry_price, contract.ask_price) if (contract and contract.ask_price > 0) else call.entry_price
    chg = roundtrip_option_charges_inr(entry_ref, max(0.05, call.stop_loss - SL_SLIPPAGE_PTS), lot)
    planned_risk = (entry_ref - call.stop_loss + SL_SLIPPAGE_PTS) * lot + chg
    max_loss = entry_ref * lot + roundtrip_option_charges_inr(entry_ref, 0.05, lot)

    score, reasons, passed = _score_contract(
        contract, call.opt_type, dte, regime, snap.rv20_pct, entry_ref, call.target, call.stop_loss
    )

    if not passed:
        action = "AVOID"
        q_status = "REJECTED_BY_QUANT"
    elif planned_risk > MAX_PLANNED_RISK_INR:
        action = "WATCH_ONLY"
        q_status = "RISK_GATE_WATCH_ONLY"
        reasons.append(f"PLANNED_RISK_EXCEEDS_500:INR {planned_risk:,.0f}")
    elif remaining_daily_budget_inr < planned_risk:
        action = "WATCH_ONLY"
        q_status = "RISK_GATE_WATCH_ONLY"
        reasons.append(f"DAILY_LOSS_BUDGET_LOW:INR {remaining_daily_budget_inr:,.0f}")
    else:
        action = "BUY_CE" if call.opt_type == "CE" else "BUY_PE"
        q_status = "QUALIFIED"

    return EvaluatedOptionCandidate(
        call=call,
        scope="NIFTY_ELIGIBLE",
        action_verdict=action,
        quant_filter_status=q_status,
        quant_regime=regime.regime,
        quant_score=score,
        lot_size=lot,
        live_ask=contract.ask_price if contract else None,
        spread_pct=round(contract.spread_pct, 2) if (contract and contract.spread_pct is not None) else None,
        delta=round(contract.delta, 3) if contract else None,
        iv=round(contract.iv, 2) if contract else None,
        dte=dte,
        planned_risk_inr=round(planned_risk, 2),
        max_possible_loss_inr=round(max_loss, 2),
        filter_reasons=tuple(reasons),
        expert_reliability=rel_text,
    )


def generate_independent_quant(
    snap: NiftyMarketSnapshot | None,
    regime: RegimeAssessment,
    remaining_daily_budget_inr: float,
    today: date,
) -> dict | None:
    """Generate Group 3 independent quantitative NIFTY assessment without ORB rules."""
    if snap is None or not snap.data_fresh:
        return {
            "group_name": "INDEPENDENT_QUANT",
            "underlying": "NIFTY",
            "verdict": "DATA_BLOCKED",
            "regime": regime.regime,
            "score": 0.0,
            "rationale": "; ".join(regime.reasons) or "Upstox live data unavailable",
        }

    if regime.regime not in {"TRENDING_UP", "TRENDING_DOWN"}:
        return {
            "group_name": "INDEPENDENT_QUANT",
            "underlying": "NIFTY",
            "verdict": "NO_TRADE",
            "regime": regime.regime,
            "score": 0.0,
            "rationale": (
                f"Regime {regime.regime} unsuitable for directional option buying ({'; '.join(regime.reasons)})"
            ),
        }

    want_type = "CE" if regime.directional_bias == "BULLISH" else "PE"
    pref_exps = [e for e in sorted(snap.chains) if 3 <= (e - today).days <= 10]
    if not pref_exps:
        pref_exps = [e for e in sorted(snap.chains) if (e - today).days >= 1]
    if not pref_exps:
        return {
            "group_name": "INDEPENDENT_QUANT",
            "underlying": "NIFTY",
            "verdict": "NO_TRADE",
            "regime": regime.regime,
            "score": 0.0,
            "rationale": "No non-expiry NIFTY chain available",
        }

    exp = pref_exps[0]
    dte = (exp - today).days
    candidates = [
        c
        for c in snap.chains[exp]
        if c.opt_type == want_type and 0.45 <= abs(c.delta) <= 0.65 and c.ask_price > 0
    ]
    if not candidates:
        return {
            "group_name": "INDEPENDENT_QUANT",
            "underlying": "NIFTY",
            "verdict": "NO_TRADE",
            "regime": regime.regime,
            "score": 0.0,
            "rationale": f"No {want_type} contract in |delta| 0.45-0.65 on {exp.isoformat()}",
        }

    # Realistic intraday stop proxy scaled to underlying 20d ATR * |delta| (never artificially tightened)
    best_payload = None
    best_key = (-1.0, 99.0)
    for c in candidates:
        sl_pts = max(12.0, round(abs(c.delta) * snap.spot_price * (snap.atr20_pct / 100.0) * 0.35, 1))
        entry_p = c.ask_price
        sl_p = max(0.05, round(entry_p - sl_pts, 1))
        tp_p = round(entry_p + 1.8 * sl_pts, 1)
        score, reasons, passed = _score_contract(c, want_type, dte, regime, snap.rv20_pct, entry_p, tp_p, sl_p)
        chg = roundtrip_option_charges_inr(entry_p, max(0.05, sl_p - SL_SLIPPAGE_PTS), c.lot_size)
        planned_risk = (entry_p - sl_p + SL_SLIPPAGE_PTS) * c.lot_size + chg
        max_loss = entry_p * c.lot_size + roundtrip_option_charges_inr(entry_p, 0.05, c.lot_size)
        sort_k = (score, -(c.spread_pct or 99.0))
        if sort_k > best_key:
            best_key = sort_k
            if not passed:
                verdict = "NO_TRADE"
            elif planned_risk > MAX_PLANNED_RISK_INR or remaining_daily_budget_inr < planned_risk:
                verdict = "WATCH_ONLY"
            else:
                verdict = "BUY_CE" if want_type == "CE" else "BUY_PE"
            best_payload = {
                "group_name": "INDEPENDENT_QUANT",
                "underlying": "NIFTY",
                "opt_type": want_type,
                "strike": c.strike,
                "expiry": exp.isoformat(),
                "instrument_key": c.instrument_key,
                "verdict": verdict,
                "regime": regime.regime,
                "score": score,
                "entry_price": entry_p,
                "target": tp_p,
                "stop_loss": sl_p,
                "lot_size": c.lot_size,
                "planned_risk_inr": round(planned_risk, 2),
                "max_possible_loss_inr": round(max_loss, 2),
                "rationale": f"delta={c.delta:+.2f}, IV={c.iv:.1f}% vs RV={snap.rv20_pct:.1f}%, "
                f"spr={c.spread_pct or 0:.2f}%, {'; '.join(regime.reasons + tuple(reasons))}",
            }
    return best_payload


def rank_candidates(
    evaluated: list[EvaluatedOptionCandidate], reliability_map: dict[str, ExpertPerformanceRow]
) -> list[EvaluatedOptionCandidate]:
    """Rank shortlisted candidates deterministically by eligibility, evidence, quant quality, and spread."""
    tier = {"BUY_CE": 0, "BUY_PE": 0, "WATCH_ONLY": 1, "AVOID": 2, "DATA_BLOCKED": 3, "RESEARCH_ONLY": 4}

    def sort_key(ev: EvaluatedOptionCandidate):
        rel = reliability_map.get(ev.call.expert)
        exp_val = rel.expectancy_inr if (rel and rel.reachable_calls >= 5) else 0.0
        return (
            tier.get(ev.action_verdict, 5),
            -ev.quant_score,
            -exp_val,
            ev.spread_pct if ev.spread_pct is not None else 99.0,
            ev.planned_risk_inr,
        )

    return sorted(evaluated, key=sort_key)


def _simulate_day_outcome(
    entry: float,
    target: float,
    stop_loss: float,
    lot_size: int,
    bars_5m: list[list],
    published_at: datetime,
) -> tuple[bool, float | None, str, float, float, float]:
    """Walk completed 5m bars strictly after publication; never use pre-publication bars or unavailable fills."""
    # Round up to next 5m candle start so an incomplete in-progress bar during publication is never used.
    pub_ist = published_at.astimezone(IST) if published_at.tzinfo else published_at.replace(tzinfo=IST)
    sec_in_bucket = (pub_ist.minute % 5) * 60 + pub_ist.second
    first_bar_dt = pub_ist.replace(second=0, microsecond=0)
    if sec_in_bucket > 0:
        first_bar_dt = first_bar_dt + timedelta(seconds=(5 * 60 - sec_in_bucket))
    cutoff_iso = first_bar_dt.isoformat()[:16]

    post_bars = [b for b in bars_5m if str(b[0])[:16] >= cutoff_iso]
    if not post_bars:
        return False, None, "NO_POST_PUBLICATION_BARS", 0.0, 0.0, 0.0

    # Entry reachable only if post-publication traded range reaches or opens <= expert entry limit.
    entry_idx = next((i for i, b in enumerate(post_bars) if float(b[3]) <= entry), None)
    if entry_idx is None:
        return False, None, "ENTRY_NOT_FILLED", 0.0, 0.0, 0.0

    fill_bar = post_bars[entry_idx]
    fill_price = min(entry, float(fill_bar[1])) if float(fill_bar[1]) <= entry else entry
    exit_p: float | None = None
    status = "EOD_CLOSE"
    for idx, b in enumerate(post_bars[entry_idx:], start=0):
        bo, bh, bl, _bc = float(b[1]), float(b[2]), float(b[3]), float(b[4])
        if idx > 0 and bo <= stop_loss:
            exit_p = max(0.05, bo - SL_SLIPPAGE_PTS)
            status = "GAP_STOP_HIT"
            break
        hit_sl = bl <= stop_loss
        # Do not grant target-hit inside the same 5m candle as limit fill unless SL wasn't hit on subsequent bars.
        hit_tp = (bh >= target) if idx > 0 else False
        if hit_sl and hit_tp:
            exit_p = max(0.05, stop_loss - SL_SLIPPAGE_PTS)
            status = "STOP_HIT_SAMEBAR"
            break
        if hit_sl:
            exit_p = max(0.05, stop_loss - SL_SLIPPAGE_PTS)
            status = "STOP_HIT"
            break
        if hit_tp:
            exit_p = target
            status = "TARGET_HIT"
            break

    if exit_p is None:
        exit_p = max(0.05, float(post_bars[-1][4]))
        status = "EOD_CLOSE"

    gross = (exit_p - fill_price) * lot_size
    chg = roundtrip_option_charges_inr(fill_price, exit_p, lot_size)
    return True, round(exit_p, 2), status, round(gross, 2), round(chg, 2), round(gross - chg, 2)


def reconcile_day_outcomes(
    day: date,
    at: datetime,
    store: OptionsIntelStore,
    client: UpstoxOptionsClient,
    snap: NiftyMarketSnapshot | None,
) -> int:
    """Evaluate all three comparison groups against actual intraday option bars and store outcomes."""
    count = 0
    calls = store.calls_for_day(day)
    if snap is None:
        return 0

    for c in calls:
        if c["underlying"] != "NIFTY":
            continue
        exp = date.fromisoformat(c["expiry"])
        contract = _find_contract(snap, exp, float(c["strike"]), c["opt_type"])
        if contract is None:
            continue
        bars = client.intraday_option_ohlc(contract.instrument_key, day)
        lot = int(c["lot_size"] or contract.lot_size)
        pub_at = datetime.fromisoformat(c["published_at"])
        reach, exit_p, status, gross, chg, net = _simulate_day_outcome(
            float(c["entry_price"]), float(c["target"]), float(c["stop_loss"]), lot, bars, pub_at
        )
        regime = str(c["quant_regime"] or "UNKNOWN")
        # Group 1: EXPERT_ORIGINAL
        store.record_outcome(
            {
                "outcome_key": f"EXPERT_ORIGINAL|{c['call_uid']}",
                "day": day.isoformat(),
                "group_name": "EXPERT_ORIGINAL",
                "ref_id": c["call_uid"],
                "expert": c["expert"],
                "underlying": c["underlying"],
                "opt_type": c["opt_type"],
                "strike": float(c["strike"]),
                "expiry": c["expiry"],
                "regime": regime,
                "actionable": c["action_verdict"] in {"BUY_CE", "BUY_PE"},
                "entry_reachable": reach,
                "planned_entry": float(c["entry_price"]),
                "exit_price": exit_p,
                "outcome_status": status,
                "lot_size": lot,
                "gross_pnl_inr": gross,
                "charges_inr": chg,
                "net_pnl_inr": net,
                "evaluated_at": at.isoformat(),
            }
        )
        count += 1

        # Group 2: STOCK_PICKER_FILTERED (only calls passing quant quality filter)
        if c["quant_filter_status"] in {"QUALIFIED", "RISK_GATE_WATCH_ONLY"}:
            store.record_outcome(
                {
                    "outcome_key": f"STOCK_PICKER_FILTERED|{c['call_uid']}",
                    "day": day.isoformat(),
                    "group_name": "STOCK_PICKER_FILTERED",
                    "ref_id": c["call_uid"],
                    "expert": c["expert"],
                    "underlying": c["underlying"],
                    "opt_type": c["opt_type"],
                    "strike": float(c["strike"]),
                    "expiry": c["expiry"],
                    "regime": regime,
                    "actionable": c["action_verdict"] in {"BUY_CE", "BUY_PE"},
                    "entry_reachable": reach,
                    "planned_entry": float(c["entry_price"]),
                    "exit_price": exit_p,
                    "outcome_status": status,
                    "lot_size": lot,
                    "gross_pnl_inr": gross,
                    "charges_inr": chg,
                    "net_pnl_inr": net,
                    "evaluated_at": at.isoformat(),
                }
            )
            count += 1

    # Group 3: INDEPENDENT_QUANT
    for q in store.quant_for_day(day):
        if q["group_name"] != "INDEPENDENT_QUANT" or not q.get("instrument_key") or not q.get("entry_price"):
            continue
        bars = client.intraday_option_ohlc(q["instrument_key"], day)
        lot = int(q["lot_size"] or snap.fut_lot_size)
        created = datetime.fromisoformat(q["created_at"])
        reach, exit_p, status, gross, chg, net = _simulate_day_outcome(
            float(q["entry_price"]), float(q["target"]), float(q["stop_loss"]), lot, bars, created
        )
        store.record_outcome(
            {
                "outcome_key": f"INDEPENDENT_QUANT|{q['id']}",
                "day": day.isoformat(),
                "group_name": "INDEPENDENT_QUANT",
                "ref_id": str(q["id"]),
                "expert": "Stock_picker Quant",
                "underlying": q["underlying"],
                "opt_type": q["opt_type"],
                "strike": float(q["strike"]),
                "expiry": q["expiry"],
                "regime": q["regime"],
                "actionable": q["verdict"] in {"BUY_CE", "BUY_PE"},
                "entry_reachable": reach,
                "planned_entry": float(q["entry_price"]),
                "exit_price": exit_p,
                "outcome_status": status,
                "lot_size": lot,
                "gross_pnl_inr": gross,
                "charges_inr": chg,
                "net_pnl_inr": net,
                "evaluated_at": at.isoformat(),
            }
        )
        count += 1
    return count
