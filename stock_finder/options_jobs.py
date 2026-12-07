"""Scheduled 09:30 and 18:15 IST Options Decision Intelligence jobs and Telegram delivery."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import date

import requests

from .engine import now_ist
from .formatter import split_text
from .options_discovery import (
    ConsolidationGroup,
    collect_expert_option_calls,
    consolidate_expert_calls,
)
from .options_intel import (
    CAPITAL_INR,
    MAX_DAILY_LOSS_INR,
    MAX_PLANNED_RISK_INR,
    EvaluatedOptionCandidate,
    RegimeAssessment,
    classify_market_regime,
    evaluate_expert_call,
    generate_independent_quant,
    rank_candidates,
    reconcile_day_outcomes,
)
from .options_store import OptionsIntelStore
from .options_upstox import NiftyMarketSnapshot, UpstoxOptionsClient

log = logging.getLogger(__name__)


def options_feature_enabled() -> bool:
    return os.environ.get("OPTIONS_INTEL_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _db_path() -> str:
    return os.environ.get("OPTIONS_INTEL_DB", "options_intel.db")


def _chat_ids() -> list[int]:
    return sorted({int(v) for v in os.environ.get("ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if v})


@contextmanager
def _job_lock(db_path: str):
    with open(db_path + ".lock", "a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def deliver_options_messages(kind: str, messages: list[str], day: date, db_path: str) -> None:
    """Idempotent outbound-only Telegram delivery using existing bot credentials."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chats = _chat_ids()
    if not token or not chats:
        raise RuntimeError("Telegram options delivery is not configured")

    OptionsIntelStore(db_path)
    day_s = day.isoformat()
    for chat_id in chats:
        with sqlite3.connect(db_path) as db:
            row = db.execute(
                "SELECT parts, next_part FROM options_report_delivery WHERE kind=? AND day=? AND chat_id=?",
                (kind, day_s, chat_id),
            ).fetchone()
            if row is None:
                parts = messages
                next_part = 0
                db.execute(
                    "INSERT OR IGNORE INTO options_report_delivery"
                    "(kind, day, chat_id, parts, next_part) VALUES (?,?,?,?,0)",
                    (kind, day_s, chat_id, json.dumps(parts, ensure_ascii=False)),
                )
            else:
                parts = json.loads(row[0])
                next_part = int(row[1])

        for idx in range(next_part, len(parts)):
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": parts[idx]},
                timeout=20,
            )
            resp.raise_for_status()
            if not resp.json().get("ok"):
                raise RuntimeError("Telegram rejected options report message")
            with sqlite3.connect(db_path) as db:
                db.execute(
                    "UPDATE options_report_delivery SET next_part=? "
                    "WHERE kind=? AND day=? AND chat_id=? AND next_part=?",
                    (idx + 1, kind, day_s, chat_id, idx),
                )


def format_morning_report(
    day: date,
    snap: NiftyMarketSnapshot | None,
    regime: RegimeAssessment,
    groups: list[ConsolidationGroup],
    ranked: list[EvaluatedOptionCandidate],
    quant_pick: dict | None,
    rejected_count: int,
    checked_count: int,
    remaining_budget: float,
) -> list[str]:
    """Build concise, structured [OPTIONS_PICKER] 09:30 IST shortlist message(s)."""
    lines = [
        f"[OPTIONS_PICKER] PAPER RESEARCH · {day:%d %b %Y} · 09:30 IST",
        f"Capital INR {CAPITAL_INR:,.0f} | Max Plan Risk INR {MAX_PLANNED_RISK_INR:,.0f} | "
        f"Daily Rem INR {remaining_budget:,.0f}/{MAX_DAILY_LOSS_INR:,.0f}",
    ]
    if snap and snap.data_fresh:
        lines.append(
            f"NIFTY Spot {snap.spot_price:,.1f} | VIX {snap.vix:.2f} ({snap.vix_chg_pct:+.1f}%) | "
            f"Regime: {regime.regime} ({regime.directional_bias}) | "
            f"Fut: {regime.futures_buildup} | OI: {regime.oi_skew_label}"
        )
    else:
        lines.append(f"Market Data: DATA_BLOCKED ({regime.regime}: {', '.join(regime.reasons)})")

    lines.append(
        f"Discovery: {len(ranked)} valid calls ({len(groups)} groups), "
        f"{rejected_count} rejected, {checked_count} sources checked."
    )

    if groups:
        lines.append("Consolidation:")
        for g in groups[:5]:
            pubs = ", ".join(sorted({c.publisher for c in g.calls}))
            lines.append(f"  - {g.underlying} {g.direction}: {g.status} ({g.independent_sources} src: {pubs})")

    nifty_ranked = [r for r in ranked if r.scope == "NIFTY_ELIGIBLE"]
    other_ranked = [r for r in ranked if r.scope == "RESEARCH_ONLY"]

    lines.append("NIFTY Candidates (Actionable/Watch):")
    if not nifty_ranked:
        lines.append("  None qualifying from current expert feeds.")
    for idx, ev in enumerate(nifty_ranked[:5], 1):
        c = ev.call
        spr_s = f"{ev.spread_pct:.2f}%" if ev.spread_pct is not None else "n/a"
        delta_s = f"{ev.delta:+.2f}" if ev.delta is not None else "n/a"
        iv_s = f"{ev.iv:.1f}%" if ev.iv is not None else "n/a"
        ask_s = f"{ev.live_ask:.1f}" if ev.live_ask is not None else "n/a"
        lines.append(
            f"  #{idx} [{ev.action_verdict}] {c.underlying} {int(c.strike)} {c.opt_type} ({c.expiry:%d %b}) | "
            f"Expert Call: Entry {c.entry_price:.1f} Tgt {c.target:.1f} SL {c.stop_loss:.1f} "
            f"({c.published_at:%d %b %H:%M} IST, {c.expert}, {c.publisher})"
        )
        lines.append(
            f"     Model Eval: Score {ev.quant_score:.0f}/100 ({ev.quant_filter_status}) | "
            f"LiveAsk={ask_s} d={delta_s} IV={iv_s} Spr={spr_s} | "
            f"PlanRisk INR {ev.planned_risk_inr:,.0f} (MaxPrem INR {ev.max_possible_loss_inr:,.0f})"
        )
        lines.append(
            f"     Reliability: {ev.expert_reliability} | "
            f"Reasons: {', '.join(ev.filter_reasons) or 'ALL_GATES_PASSED'} "
            f"| Source: {c.source_url}"
        )

    if quant_pick:
        lines.append("Independent Quantitative Assessment (Non-ORB):")
        if quant_pick.get("strike"):
            lines.append(
                f"  [{quant_pick['verdict']}] NIFTY {int(quant_pick['strike'])} {quant_pick['opt_type']} "
                f"({quant_pick['expiry']}) Ask {quant_pick['entry_price']:.1f} Tgt {quant_pick['target']:.1f} "
                f"SL {quant_pick['stop_loss']:.1f} | Score {quant_pick['score']:.0f}/100 | "
                f"PlanRisk INR {quant_pick['planned_risk_inr']:,.0f} "
                f"(MaxPrem INR {quant_pick['max_possible_loss_inr']:,.0f})"
            )
            lines.append(f"  Detail: {quant_pick['rationale']}")
        else:
            lines.append(f"  [{quant_pick['verdict']}] {quant_pick['rationale']}")

    if other_ranked:
        lines.append("Other Index/Stock Options Recorded (RESEARCH_ONLY, No Actionable Signal):")
        for ev in other_ranked[:5]:
            c = ev.call
            lines.append(
                f"  - [RESEARCH_ONLY] {c.underlying} {int(c.strike)} {c.opt_type} ({c.expiry:%d %b}) | "
                f"Expert Call: Entry {c.entry_price:.1f} Tgt {c.target:.1f} SL {c.stop_loss:.1f} "
                f"({c.expert}, {c.publisher}) | {c.source_url}"
            )

    return split_text("\n".join(lines))


def format_evening_report(day: date, store: OptionsIntelStore, evaluated_cnt: int) -> list[str]:
    """Build 18:15 IST three-group outcome & expert-reliability comparison report."""
    day_groups = store.compare_three_groups(day)
    cum_groups = store.compare_three_groups(None)
    rankings = store.expert_reliability_rankings()
    lines = [
        f"[OPTIONS_PICKER] PAPER EOD OUTCOME ASSESSMENT · {day:%d %b %Y} · 18:15 IST",
        f"Evaluated NIFTY records today: {evaluated_cnt}",
        "Today's 3-Group Comparison:",
    ]
    for g in day_groups:
        pf_s = f"{g.profit_factor:.2f}" if g.profit_factor is not None else "n/a"
        lines.append(
            f"  - {g.group_name}: eval={g.total_evaluated}, filled={g.reachable_count}, "
            f"W/L={g.wins}/{g.losses}, Net=INR {g.net_pnl_inr:,.0f}, Exp=INR {g.expectancy_inr:,.0f}, PF={pf_s}"
        )
    lines.append("Cumulative 3-Group Comparison:")
    for g in cum_groups:
        pf_s = f"{g.profit_factor:.2f}" if g.profit_factor is not None else "n/a"
        lines.append(
            f"  - {g.group_name}: eval={g.total_evaluated}, filled={g.reachable_count}, "
            f"W/L={g.wins}/{g.losses}, Net=INR {g.net_pnl_inr:,.0f}, Exp=INR {g.expectancy_inr:,.0f}, PF={pf_s}"
        )
    lines.append("Expert Reliability Rankings (Empirical Outcomes Only):")
    if not rankings:
        lines.append("  No closed expert outcomes recorded yet.")
    for r in rankings[:8]:
        pf_s = f"{r.profit_factor:.2f}" if r.profit_factor is not None else "n/a"
        lines.append(
            f"  - {r.expert}: {r.reliability_label} | filled={r.reachable_calls}/{r.total_calls} "
            f"W/L={r.wins}/{r.losses} Net=INR {r.net_pnl_inr:,.0f} PF={pf_s}"
        )
    return split_text("\n".join(lines))


def run_morning(send: bool = True, force: bool = False) -> str:
    """Execute 09:30 IST expert discovery, Upstox live scoring, and shortlist publication."""
    if send and not force and not options_feature_enabled():
        log.info("OPTIONS_INTEL_ENABLED is off; skipping morning options run")
        return "OPTIONS_INTEL_DISABLED"
    at = now_ist()
    day = at.date()
    db_path = _db_path()
    store = OptionsIntelStore(db_path)

    with _job_lock(db_path):
        calls, rejected, checked, failed = collect_expert_option_calls(day)
        for rej in rejected:
            store.record_rejection(day, at, rej.publisher, rej.source_url, rej.title, rej.reason)

        client = UpstoxOptionsClient()
        snap = None
        if client.configured:
            try:
                snap = client.market_snapshot(at)
            except Exception as exc:
                log.warning("Upstox snapshot failed: %s", type(exc).__name__)
        regime = (
            classify_market_regime(snap)
            if snap is not None
            else RegimeAssessment(
                "UNKNOWN", "NEUTRAL", "UNKNOWN", "UNKNOWN", None, ("UPSTOX_TOKEN_OR_FETCH_UNAVAILABLE",)
            )
        )

        rem_budget = max(0.0, MAX_DAILY_LOSS_INR - store.daily_realized_loss_inr(day))
        rel_map = {r.expert: r for r in store.expert_reliability_rankings()}
        evaluated = [evaluate_expert_call(c, snap, regime, rem_budget, rel_map, day) for c in calls]
        ranked = rank_candidates(evaluated, rel_map)

        for ev in ranked:
            c = ev.call
            store.record_expert_call(
                {
                    "call_uid": c.call_uid,
                    "discovered_day": day.isoformat(),
                    "discovered_at": at.isoformat(),
                    "published_at": c.published_at.isoformat(),
                    "publisher": c.publisher,
                    "expert": c.expert,
                    "source_url": c.source_url,
                    "underlying": c.underlying,
                    "opt_type": c.opt_type,
                    "strike": c.strike,
                    "expiry": c.expiry.isoformat(),
                    "entry_price": c.entry_price,
                    "target": c.target,
                    "stop_loss": c.stop_loss,
                    "rationale": c.rationale,
                    "scope": ev.scope,
                    "action_verdict": ev.action_verdict,
                    "quant_filter_status": ev.quant_filter_status,
                    "quant_regime": ev.quant_regime,
                    "quant_score": ev.quant_score,
                    "planned_risk_inr": ev.planned_risk_inr,
                    "max_possible_loss_inr": ev.max_possible_loss_inr,
                    "lot_size": ev.lot_size,
                    "filter_reasons": "; ".join(ev.filter_reasons),
                }
            )

        quant_pick = generate_independent_quant(snap, regime, rem_budget, day)
        if quant_pick:
            store.record_quant_recommendation(
                {
                    "day": day.isoformat(),
                    "created_at": at.isoformat(),
                    **quant_pick,
                }
            )

        groups = consolidate_expert_calls(calls)
        messages = format_morning_report(
            day, snap, regime, groups, ranked, quant_pick, len(rejected), len(checked), rem_budget
        )
        if send:
            deliver_options_messages("options_morning", messages, day, db_path)
        return "\n\n".join(messages)


def run_evening(send: bool = True, force: bool = False) -> str:
    """Execute 18:15 IST outcome verification across all 3 comparison groups."""
    if send and not force and not options_feature_enabled():
        log.info("OPTIONS_INTEL_ENABLED is off; skipping evening options run")
        return "OPTIONS_INTEL_DISABLED"
    at = now_ist()
    day = at.date()
    db_path = _db_path()
    store = OptionsIntelStore(db_path)

    with _job_lock(db_path):
        client = UpstoxOptionsClient()
        snap = None
        if client.configured:
            try:
                snap = client.market_snapshot(at)
            except Exception as exc:
                log.warning("Upstox EOD snapshot failed: %s", type(exc).__name__)
        cnt = reconcile_day_outcomes(day, at, store, client, snap)
        messages = format_evening_report(day, store, cnt)
        if send:
            deliver_options_messages("options_evening", messages, day, db_path)
        return "\n\n".join(messages)
