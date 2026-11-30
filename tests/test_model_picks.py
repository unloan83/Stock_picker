from datetime import datetime, timedelta
import sqlite3

import pandas as pd

from stock_finder.engine import IST
from stock_finder.formatter import format_reply
from stock_finder.model_picks import pick_summary, select_picks
from stock_finder.models import Score, StockReport
from stock_finder.store import RecommendationLog
from stock_finder.performance import todays_list, weekly_report
from tests.fakes import FakeMarket

AT = datetime(2026, 11, 30, 9, 25, tzinfo=IST)


def frame(growth, today=1000000):
    idx = pd.bdate_range(end=AT.date(), periods=90, tz=IST)
    values = [100 * (1 + growth) ** i for i in range(len(idx))]
    values[-1] = today
    return pd.DataFrame({"Open": values, "Close": values}, index=idx)


def stock(symbol, score=80, verdict="LONG TERM"):
    return StockReport(symbol, 100, verdict, long_term=Score(score))


def test_history_gates_rank_and_inline_label(tmp_path):
    store = RecommendationLog(str(tmp_path / "db"))
    for days in [24, 17, 10]:
        store.record(AT - timedelta(days=days), None, [stock("BACKED")])
    reports = [stock("BACKED"), stock("PRICE", 99), stock("WEAK", 99),
               stock("NO", 99, "NOT RECOMMENDED"), stock("MISSING")]
    md = FakeMarket({"NIFTY": frame(.001), "BACKED": frame(.004),
                     "PRICE": frame(.003), "WEAK": frame(-.002, today=1e12), "NO": frame(.006)})
    picks, status = select_picks(reports, md, AT, store)
    assert [r.symbol for r in picks] == ["BACKED", "PRICE"]
    assert "record-backed" in picks[0].pick_of_day and "price-history only" in picks[1].pick_of_day
    assert reports[2].pick_of_day is None and reports[3].pick_of_day is None
    text = "\n".join(format_reply(reports, [], AT, daily_pick_summary=pick_summary(picks, status)))
    assert "Model's Pick of the Day (long-term research): BACKED, PRICE" in text
    assert "Model's Pick of the Day — #1" in text
    store.record(AT, None, reports)
    saved = store.between(AT, AT + timedelta(seconds=1), 7)
    assert saved[0].pick_of_day == picks[0].pick_of_day
    assert "Model's Pick of the Day" in todays_list(store, AT + timedelta(minutes=1), 7)


def test_no_lookahead_and_no_forced_picks():
    reports = [stock("WEAK"), stock("MISSING")]
    md = FakeMarket({"NIFTY": frame(.001), "WEAK": frame(-.002, today=1e12)})
    picks, status = select_picks(reports, md, AT)
    assert picks == [] and "NONE" in pick_summary(picks, status)


def test_prior_misses_veto_even_with_recent_strength(tmp_path):
    store = RecommendationLog(str(tmp_path / "db"))
    for days in [52, 45, 38]:
        store.record(AT - timedelta(days=days), None, [stock("REVERSAL")])
    prices = frame(.003)
    # Earlier decline, then strong recovery; recent trend alone would pass.
    prices.iloc[:65, :] = [[100 * .995 ** i] * 2 for i in range(65)]
    md = FakeMarket({"NIFTY": frame(.001), "REVERSAL": prices})
    picks, _ = select_picks([stock("REVERSAL")], md, AT, store)
    assert not picks


def test_record_transaction_rollback(tmp_path):
    store = RecommendationLog(str(tmp_path / "db"))
    r = stock("ABC")
    r.pick_of_day = "#1"
    try:
        with sqlite3.connect(store.path) as db:
            store.record(AT, None, [r], connection=db)
            raise RuntimeError("simulate snapshot failure")
    except RuntimeError:
        pass
    assert store.between(AT, AT + timedelta(seconds=1)) == []



def test_daily_run_persists_picks_and_replays_original_snapshot(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from stock_finder import daily_picks

    path = str(tmp_path / "daily.db")
    md = FakeMarket({"NIFTY": frame(.001), "ABC": frame(.004), "WEAK": frame(-.002)})
    monkeypatch.setenv("STOCK_FINDER_DB", path)
    monkeypatch.setattr(daily_picks, "now_ist", lambda: AT)
    monkeypatch.setattr(daily_picks, "SymbolResolver",
                        lambda _: SimpleNamespace(equity_list=lambda: {"ABC": "ABC", "WEAK": "WEAK"}))
    monkeypatch.setattr(daily_picks, "collect", lambda *_: ([], ["test"], []))
    monkeypatch.setattr(daily_picks, "shortlist",
                        lambda *_: [SimpleNamespace(symbol="ABC"), SimpleNamespace(symbol="WEAK")])
    monkeypatch.setattr(daily_picks, "FreeMarketData", lambda: md)
    monkeypatch.setattr(daily_picks, "analyse_all", lambda *_: [stock("ABC"), stock("WEAK")])
    sent = []
    monkeypatch.setattr(daily_picks, "_deliver", lambda messages, *_: sent.append(messages))
    first = daily_picks.run()
    assert "Model's Pick of the Day (long-term research): ABC" in first
    rows = RecommendationLog(path).between(AT, AT + timedelta(seconds=1))
    assert len(rows) == 2 and rows[0].pick_of_day and rows[1].pick_of_day is None
    assert daily_picks._saved_report(AT.date(), path) == sent[0]
    monkeypatch.setattr(daily_picks, "analyse_all",
                        lambda *_: (_ for _ in ()).throw(AssertionError("retry must not analyse again")))
    assert daily_picks.run() == first
    assert sent[0] == sent[1]
    assert len(RecommendationLog(path).between(AT, AT + timedelta(seconds=1))) == 2


def test_daily_picks_cap_and_weekly_subtotal(tmp_path):
    reports = [stock(f"S{i}", 80 + i) for i in range(5)]
    md = FakeMarket({"NIFTY": frame(.001), **{r.symbol: frame(.003) for r in reports}})
    picks, _ = select_picks(reports, md, AT)
    assert [r.symbol for r in picks] == ["S4", "S3", "S2"]
    store = RecommendationLog(str(tmp_path / "db"))
    store.record(AT, None, reports)
    text = weekly_report(store, md, AT + timedelta(days=5), 1)
    assert "Model's Pick of the Day (weekly early read):" in text



def test_manual_history_is_counted_once_and_other_chat_excluded(tmp_path):
    store = RecommendationLog(str(tmp_path / "db"))
    for days in [24, 17, 10]:
        ts = AT - timedelta(days=days)
        store.record(ts, 1, [stock("OWN")])
        store.record(ts + timedelta(minutes=1), None, [stock("OWN")])
        store.record(ts, 2, [stock("OTHER")])
    md = FakeMarket({"NIFTY": frame(.001), "OWN": frame(.004), "OTHER": frame(.004)})
    picks, _ = select_picks([stock("OWN"), stock("OTHER")], md, AT, store, 1)
    assert "record-backed, 3 hit/0 miss" in picks[0].pick_of_day
    assert "price-history only, 0/3" in picks[1].pick_of_day
    # A manual-only symbol also gets record-backed status for the owning chat.
    for days in [24, 17, 10]:
        store.record(AT - timedelta(days=days), 1, [stock("MANUAL")])
    md._daily["MANUAL"] = frame(.004)
    picks, _ = select_picks([stock("MANUAL")], md, AT, store, 1)
    assert "record-backed, 3 hit/0 miss" in picks[0].pick_of_day
    picks, _ = select_picks([stock("MANUAL")], md, AT, store)
    assert "price-history only, 0/3" in picks[0].pick_of_day



def test_manual_bot_records_and_labels_own_request(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from stock_finder import bot

    store = RecommendationLog(str(tmp_path / "db"))
    for days in [24, 17, 10]:
        store.record(AT - timedelta(days=days), 1, [stock("TCS")])
    md = FakeMarket({"NIFTY": frame(.001), "TCS": frame(.004)})
    monkeypatch.setattr(bot, "now_ist", lambda: AT)
    monkeypatch.setattr(bot, "analyse_all", lambda *_: [stock("TCS")])
    sent = []

    async def reply(text):
        sent.append(text)

    message = SimpleNamespace(text="TCS", chat_id=1, reply_text=reply)
    update = SimpleNamespace(effective_chat=SimpleNamespace(id=1), effective_message=message)
    context = SimpleNamespace(bot_data={"allowed": {1}, "log": store, "md": md, "resolver": None})
    asyncio.run(bot.analyse_msg(update, context))
    records = store.between(AT, AT + timedelta(seconds=1), 1)
    assert len(records) == 1 and records[0].chat_id == 1
    assert "manual-request candidate" in records[0].pick_of_day
    assert "record-backed, 3 hit/0 miss" in records[0].pick_of_day
    assert "Model's Pick of the Day" in "\n".join(sent)
    assert store.between(AT, AT + timedelta(seconds=1), 2) == []
