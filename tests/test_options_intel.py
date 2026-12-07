"""Tests for Options Decision Intelligence & Expert Discovery (isolated from equity suite)."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta

from stock_finder.engine import IST
from stock_finder.options_discovery import (
    ExpertOptionCall,
    consolidate_expert_calls,
    extract_option_call_from_text,
    parse_hdfc_sky_html,
)
from stock_finder.options_intel import (
    classify_market_regime,
    evaluate_expert_call,
    generate_independent_quant,
    rank_candidates,
    reconcile_day_outcomes,
)
from stock_finder.options_jobs import deliver_options_messages, options_feature_enabled, run_evening, run_morning
from stock_finder.options_store import OptionsIntelStore
from stock_finder.options_upstox import NiftyMarketSnapshot, OptionContractSnapshot


def _hdfc_html(payload_objs: list[dict]) -> str:
    joined = json.dumps(payload_objs)
    escaped = json.dumps(joined)[1:-1]
    return f'<script>self.__next_f.push([1,"prefix {escaped} suffix"])</script>'


def _make_snapshot(
    as_of: datetime, spot: float = 25730.0, fresh: bool = True, cheap_ask: float | None = None
) -> NiftyMarketSnapshot:
    exp = date(2026, 12, 15)
    ask_ce = cheap_ask if cheap_ask is not None else 210.0
    contracts = [
        OptionContractSnapshot(
            instrument_key="NSE_FO|42752",
            underlying="NIFTY",
            expiry=exp,
            strike=25750.0,
            opt_type="CE",
            lot_size=65,
            ltp=ask_ce - 0.5,
            bid_price=ask_ce - 0.8,
            bid_qty=650,
            ask_price=ask_ce,
            ask_qty=650,
            volume=900_000,
            oi=4_000_000.0,
            prev_oi=3_500_000.0,
            delta=0.52,
            gamma=0.001,
            theta=-15.0,
            vega=15.0,
            iv=16.0,
        ),
        OptionContractSnapshot(
            instrument_key="NSE_FO|42753",
            underlying="NIFTY",
            expiry=exp,
            strike=25750.0,
            opt_type="PE",
            lot_size=65,
            ltp=199.5,
            bid_price=199.0,
            bid_qty=650,
            ask_price=200.0,
            ask_qty=650,
            volume=1_100_000,
            oi=5_000_000.0,
            prev_oi=3_900_000.0,
            delta=-0.48,
            gamma=0.001,
            theta=-14.0,
            vega=15.0,
            iv=15.0,
        ),
    ]
    return NiftyMarketSnapshot(
        as_of=as_of,
        spot_price=spot,
        spot_open=25700.0,
        prev_close=25680.0,
        prev_high=25720.0,
        prev_low=25580.0,
        ema20=25500.0,
        ema50=25300.0,
        atr20_pct=0.80,
        rv20_pct=15.0,
        vix=15.2,
        vix_prev=15.0,
        vix_chg_pct=1.33,
        fut_key="NSE_FO|58875",
        fut_ltp=25860.0,
        fut_vwap=25820.0,
        fut_oi=12_200_000.0,
        fut_open_oi=11_900_000.0,
        fut_price_chg_pct=0.25,
        fut_lot_size=65,
        expiries=(exp,),
        chains={exp: contracts},
        data_fresh=fresh,
        stale_reason=None if fresh else "STALE_SPOT_AGE:1200s",
    )


def test_hdfc_sky_extraction_rejects_expired_stale_closed_incomplete_and_dupes():
    today = date(2026, 12, 7)
    objs = [
        {
            "stockName": "NIFTY",
            "fullName": "Nifty • 15 Dec 2026 • 25750 • Call",
            "stockStatus": "open",
            "recoPrice": "210",
            "recommendation": "buy",
            "targetPrice": "275",
            "stopLoss": 180,
            "date": "07 Dec 2026",
            "duration": "option",
            "permalink": "/research/derivatives-recommendations/options/nifty-15-dec-2026-25750-call-nse",
        },
        # Duplicate of same contract
        {
            "stockName": "NIFTY",
            "fullName": "Nifty • 15 Dec 2026 • 25750 • Call",
            "stockStatus": "open",
            "recoPrice": "210",
            "recommendation": "buy",
            "targetPrice": "275",
            "stopLoss": 180,
            "date": "07 Dec 2026",
            "duration": "option",
            "permalink": "/research/derivatives-recommendations/options/nifty-15-dec-2026-25750-call-nse",
        },
        # Closed call
        {
            "stockName": "NIFTY",
            "fullName": "Nifty • 15 Dec 2026 • 25800 • Call",
            "stockStatus": "closed",
            "recoPrice": "180",
            "recommendation": "buy",
            "targetPrice": "240",
            "stopLoss": 150,
            "date": "07 Dec 2026",
            "duration": "option",
            "permalink": "/x",
        },
        # Expired contract
        {
            "stockName": "SENSEX",
            "fullName": "Sensex • 03 Dec 2026 • 83200 • Call",
            "stockStatus": "open",
            "recoPrice": "146",
            "recommendation": "buy",
            "targetPrice": "300",
            "stopLoss": 78,
            "date": "07 Dec 2026",
            "duration": "option",
            "permalink": "/y",
        },
        # Missing stop loss
        {
            "stockName": "TECHM",
            "fullName": "Techm • 29 Dec 2026 • 920 • Call",
            "stockStatus": "open",
            "recoPrice": "28.85",
            "recommendation": "buy",
            "targetPrice": "50",
            "stopLoss": None,
            "date": "07 Dec 2026",
            "duration": "option",
            "permalink": "/z",
        },
    ]
    acc, rej = parse_hdfc_sky_html(_hdfc_html(objs), "https://hdfcsky.com/research", today)
    assert len(acc) == 1
    assert acc[0].underlying == "NIFTY" and acc[0].strike == 25750.0 and acc[0].opt_type == "CE"
    reasons = {r.reason for r in rej}
    assert {"DUPLICATE_CALL", "CLOSED_CALL:closed", "EXPIRED_CONTRACT", "INCOMPLETE_OPTION_PARAMS"} <= reasons


def test_text_extraction_rejects_paywall_futures_and_missing_fields():
    today = date(2026, 12, 7)
    now = datetime(2026, 12, 7, 9, 20, tzinfo=IST)
    c1, err1 = extract_option_call_from_text(
        "Unlock Access to All Exclusives with ETPrime BUY NIFTY 15 Dec 2026 25750 CE at 200 Target 260 SL 170",
        "The Economic Times",
        "https://economictimes.indiatimes.com/x",
        now,
        today,
    )
    assert c1 is None and err1 == "PAYWALLED_OR_MASKED"

    c2, err2 = extract_option_call_from_text(
        "Buy Nifty December futures around 25,830 with stop-loss at 25,570 and target 26,400",
        "Moneycontrol",
        "https://www.moneycontrol.com/x",
        now,
        today,
    )
    assert c2 is None and err2 == "FUTURES_ONLY"

    c3, err3 = extract_option_call_from_text(
        "Buy NIFTY 15 Dec 2026 25750 CE at 200 Target 260 Stop Loss 170 by Analyst Demo",
        "Mint",
        "https://www.livemint.com/x",
        now,
        today,
    )
    assert err3 is None and c3 is not None and c3.expert == "Analyst Demo" and c3.stop_loss == 170.0


def test_consolidation_consensus_and_disagreement():
    exp = date(2026, 12, 15)
    t = datetime(2026, 12, 7, 9, 15, tzinfo=IST)
    calls = [
        ExpertOptionCall("1", "HDFC Sky", "Exp A", "https://a", t, "NIFTY", "CE", 25750, exp, 210, 270, 180, "r"),
        ExpertOptionCall("2", "Mint", "Exp B", "https://b", t, "NIFTY", "CE", 25800, exp, 185, 240, 160, "r"),
        ExpertOptionCall("3", "Upstox", "Exp C", "https://c", t, "BANKNIFTY", "CE", 64000, exp, 300, 400, 250, "r"),
        ExpertOptionCall("4", "5paisa", "Exp D", "https://d", t, "BANKNIFTY", "PE", 63800, exp, 280, 380, 230, "r"),
    ]
    groups = consolidate_expert_calls(calls)
    by_key = {(g.underlying, g.direction): g for g in groups}
    assert by_key[("NIFTY", "BULLISH_CE")].status == "CONSENSUS"
    assert by_key[("NIFTY", "BULLISH_CE")].independent_sources == 2
    assert by_key[("BANKNIFTY", "BULLISH_CE")].status == "DISAGREEMENT"
    assert by_key[("BANKNIFTY", "BEARISH_PE")].status == "DISAGREEMENT"


def test_risk_gate_enforces_watch_only_and_non_nifty_isolation():
    at = datetime(2026, 12, 7, 9, 30, tzinfo=IST)
    snap = _make_snapshot(at)
    regime = classify_market_regime(snap)
    assert regime.regime == "TRENDING_UP"

    # Realistic NIFTY 15 Dec 25750 CE SL=180 (30 pts * 65 = 1,950 > 500) -> must be WATCH_ONLY!
    call = ExpertOptionCall(
        "uid1", "HDFC Sky", "Devarsh Vakil", "https://hdfcsky.com/1", at,
        "NIFTY", "CE", 25750.0, date(2026, 12, 15), 210.0, 275.0, 180.0, "Momentum",
    )
    ev = evaluate_expert_call(call, snap, regime, 1000.0, {}, at.date())
    assert ev.action_verdict == "WATCH_ONLY"
    assert ev.quant_filter_status == "RISK_GATE_WATCH_ONLY"
    assert ev.planned_risk_inr > 500.0
    assert ev.max_possible_loss_inr > 13000.0

    # Independent quant assessment on the same chain also refuses exceeding INR 500 -> WATCH_ONLY
    q = generate_independent_quant(snap, regime, 1000.0, at.date())
    assert q is not None and q["verdict"] == "WATCH_ONLY"

    # Non-NIFTY recorded as RESEARCH_ONLY
    techm = ExpertOptionCall(
        "uid2", "HDFC Sky", "Devarsh Vakil", "https://hdfcsky.com/2", at,
        "TECHM", "CE", 920.0, date(2026, 12, 29), 28.85, 50.0, 23.0, "Stock option",
    )
    ev_other = evaluate_expert_call(techm, snap, regime, 1000.0, {}, at.date())
    assert ev_other.action_verdict == "RESEARCH_ONLY"

    # Stale data blocks NIFTY decision cleanly
    stale_snap = _make_snapshot(at, fresh=False)
    ev_stale = evaluate_expert_call(call, stale_snap, classify_market_regime(stale_snap), 1000.0, {}, at.date())
    assert ev_stale.action_verdict == "DATA_BLOCKED"

    # Ranking puts higher-tier / feasible items above RESEARCH_ONLY
    ranked = rank_candidates([ev_other, ev], {})
    assert ranked[0].call.underlying == "NIFTY"


def test_store_three_group_outcomes_and_unproven_rankings(tmp_path):
    db_path = str(tmp_path / "options_intel.db")
    store = OptionsIntelStore(db_path)
    day = date(2026, 12, 7)
    at = datetime(2026, 12, 7, 9, 30, tzinfo=IST)
    snap = _make_snapshot(at)

    store.record_expert_call(
        {
            "call_uid": "uid_nifty_1",
            "discovered_day": day.isoformat(),
            "discovered_at": at.isoformat(),
            "published_at": at.isoformat(),
            "publisher": "HDFC Sky",
            "expert": "Expert A",
            "source_url": "https://hdfcsky.com/x",
            "underlying": "NIFTY",
            "opt_type": "CE",
            "strike": 25750.0,
            "expiry": "2026-12-15",
            "entry_price": 210.0,
            "target": 260.0,
            "stop_loss": 180.0,
            "rationale": "Breakout",
            "scope": "NIFTY_ELIGIBLE",
            "action_verdict": "WATCH_ONLY",
            "quant_filter_status": "RISK_GATE_WATCH_ONLY",
            "quant_regime": "TRENDING_UP",
            "quant_score": 85.0,
            "planned_risk_inr": 2050.0,
            "max_possible_loss_inr": 13700.0,
            "lot_size": 65,
            "filter_reasons": "PLANNED_RISK_EXCEEDS_500",
        }
    )
    store.record_quant_recommendation(
        {
            "day": day.isoformat(),
            "created_at": at.isoformat(),
            "group_name": "INDEPENDENT_QUANT",
            "underlying": "NIFTY",
            "opt_type": "CE",
            "strike": 25750.0,
            "expiry": "2026-12-15",
            "instrument_key": "NSE_FO|42752",
            "verdict": "WATCH_ONLY",
            "regime": "TRENDING_UP",
            "score": 85.0,
            "entry_price": 210.0,
            "target": 260.0,
            "stop_loss": 180.0,
            "lot_size": 65,
            "planned_risk_inr": 2050.0,
            "max_possible_loss_inr": 13700.0,
            "rationale": "Quant test",
        }
    )

    class FakeUpstox:
        def intraday_option_ohlc(self, ik, d):
            # Reaches entry 210, then hits target 260 in subsequent bar
            return [
                ["2026-12-07T09:35:00+05:30", 212.0, 214.0, 209.0, 213.0, 1000, 10000],
                ["2026-12-07T09:40:00+05:30", 213.0, 265.0, 212.0, 262.0, 2000, 11000],
            ]

    n = reconcile_day_outcomes(day, at + timedelta(hours=8), store, FakeUpstox(), snap)  # type: ignore[arg-type]
    assert n == 3  # EXPERT_ORIGINAL + STOCK_PICKER_FILTERED + INDEPENDENT_QUANT
    groups = {g.group_name: g for g in store.compare_three_groups(day)}
    assert groups["EXPERT_ORIGINAL"].wins == 1 and groups["EXPERT_ORIGINAL"].net_pnl_inr > 0
    assert groups["STOCK_PICKER_FILTERED"].wins == 1
    assert groups["INDEPENDENT_QUANT"].wins == 1

    rankings = store.expert_reliability_rankings()
    assert len(rankings) == 1
    assert rankings[0].reliability_label.startswith("UNESTABLISHED")


def test_feature_flag_and_idempotent_telegram_delivery(tmp_path, monkeypatch):
    monkeypatch.delenv("OPTIONS_INTEL_ENABLED", raising=False)
    assert options_feature_enabled() is False
    assert run_morning(send=True) == "OPTIONS_INTEL_DISABLED"
    assert run_evening(send=True) == "OPTIONS_INTEL_DISABLED"

    db = str(tmp_path / "opt_deliv.db")
    sent = []

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True}

    def fake_post(url, json, timeout):
        sent.append((json["chat_id"], json["text"]))
        return Resp()

    from stock_finder import options_jobs

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "MOCK_TOKEN")
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "90001")
    monkeypatch.setattr(options_jobs.requests, "post", fake_post)

    msgs = ["[OPTIONS_PICKER] PAPER RESEARCH shortlist part 1"]
    deliver_options_messages("options_morning", msgs, date(2026, 12, 7), db)
    deliver_options_messages("options_morning", msgs, date(2026, 12, 7), db)
    assert len(sent) == 1
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT next_part FROM options_report_delivery").fetchone()[0] == 1


def test_outcome_ignores_pre_publication_bars_and_unfilled_entries():
    from stock_finder.options_discovery import _extract_hdfc_detail_rationale
    from stock_finder.options_intel import _simulate_day_outcome

    html = "<div>Devarsh Vakil</div><span>Call History</span><span>Call Open 7th Dec 26 10:18:21</span>"
    expert, _rat, pub_dt = _extract_hdfc_detail_rationale(html)
    assert expert == "Devarsh Vakil (HDFC Securities)"
    assert pub_dt == datetime(2026, 12, 7, 10, 18, 21, tzinfo=IST)

    # Bar at 10:15 had low 85 (preceding 10:18:21 open!), bar at 10:20 stayed above 92 -> MUST NOT FILL!
    bars = [
        ["2026-12-07T10:15:00+05:30", 100.0, 102.0, 85.0, 95.0, 1000, 1000],
        ["2026-12-07T10:20:00+05:30", 96.0, 140.0, 92.0, 138.0, 1000, 1000],
    ]
    reach, exit_p, status, _g, _c, net = _simulate_day_outcome(90.0, 135.0, 64.0, 65, bars, pub_dt)
    assert reach is False and exit_p is None and status == "ENTRY_NOT_FILLED" and net == 0.0

    # If zero bars exist at/after next 5m boundary 10:20 -> NO_POST_PUBLICATION_BARS (never falls back to pre-pub)
    reach2, _, status2, _, _, _ = _simulate_day_outcome(90.0, 135.0, 64.0, 65, bars[:1], pub_dt)
    assert reach2 is False and status2 == "NO_POST_PUBLICATION_BARS"


def test_morning_report_keeps_research_only_and_separates_expert_from_model():
    from stock_finder.options_jobs import format_morning_report

    at = datetime(2026, 12, 7, 9, 30, tzinfo=IST)
    snap = _make_snapshot(at)
    regime = classify_market_regime(snap)
    c_nifty = ExpertOptionCall(
        "u1", "HDFC Sky", "Devarsh Vakil", "https://hdfcsky.com/n", at,
        "NIFTY", "CE", 25750.0, date(2026, 12, 15), 210.0, 275.0, 180.0, "Mom",
    )
    c_stock = ExpertOptionCall(
        "u2", "HDFC Sky", "Devarsh Vakil", "https://hdfcsky.com/t", at,
        "TECHM", "CE", 920.0, date(2026, 12, 29), 28.85, 50.0, 23.0, "Mom",
    )
    ev1 = evaluate_expert_call(c_nifty, snap, regime, 1000.0, {}, at.date())
    ev2 = evaluate_expert_call(c_stock, snap, regime, 1000.0, {}, at.date())
    txt = "\n".join(format_morning_report(at.date(), snap, regime, [], [ev1, ev2], None, 0, 1, 1000.0))
    assert "[OPTIONS_PICKER]" in txt
    assert "Expert Call: Entry 210.0 Tgt 275.0 SL 180.0" in txt
    assert "Model Eval:" in txt
    assert "[RESEARCH_ONLY] TECHM 920 CE" in txt and "https://hdfcsky.com/t" in txt
