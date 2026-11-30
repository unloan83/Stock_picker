from datetime import date, datetime
import pandas as pd
from stock_finder.engine import IST
from stock_finder.models import Score, StockReport
from stock_finder.performance import weekly_report, todays_list
from stock_finder.store import RecommendationLog
from stock_finder.bot import latest_weekly_time
from tests.fakes import FakeMarket


def at(day, hour=9):
    return datetime(2026, 11, day, hour, 40 if hour == 9 else 0, tzinfo=IST)


def frame(days, growth):
    idx = pd.DatetimeIndex([pd.Timestamp(d, tz=IST) for d in days])
    values = [100 * (1 + growth) ** i for i in range(len(days))]
    return pd.DataFrame({"Open": values, "Close": values}, index=idx)


def test_automated_weekly_recovery_and_chat_isolation(tmp_path):
    store = RecommendationLog(str(tmp_path / "log.db"))
    store.record(at(23), None, [StockReport("TCS", 100, "LONG TERM", long_term=Score(80))])
    store.record(at(23), 1, [StockReport("INFY", 100, "NOT RECOMMENDED")])
    store.record(at(23), 2, [StockReport("OTHER", 100, "LONG TERM")])
    days = [date(2026, 11, 23), date(2026, 11, 27), date(2026, 11, 30)]
    stock = frame(days, .1)
    stock.iloc[-1, stock.columns.get_loc("Close")] = 1
    md = FakeMarket({"TCS": stock, "INFY": frame(days, -.1), "NIFTY": frame(days, 0)})
    report = weekly_report(store, md, at(28, 10), 1, historical=True)
    assert "2 hit · 0 fail" in report
    assert "1 automated" in report and "TCS" in report and "INFY" in report and "OTHER" not in report
    assert "TCS" in todays_list(store, at(23, 12), 1)
    assert "INFY" not in todays_list(store, at(23, 12), 2)
    assert store.between(at(23, 0), at(28, 10), 1)[0].long_term_score == 80
    assert latest_weekly_time(at(30, 11)) == at(28, 10)


def test_no_data_is_not_missing_records(tmp_path):
    store = RecommendationLog(str(tmp_path / "log.db"))
    store.record(at(23), None, [StockReport("TCS", None, "NO DATA")])
    report = weekly_report(store, FakeMarket({}), at(28, 10), 1)
    assert "Records exist" in report and "1 without evaluable verdict" in report



def test_monthly_uses_matured_manual_and_automated_calls_and_cutoff(tmp_path):
    from stock_finder.monthly import monthly_report

    store = RecommendationLog(str(tmp_path / "log.db"))
    for day in [2, 3, 4, 27]:
        store.record(at(day), None, [StockReport("GOOD", 100, "LONG TERM", long_term=Score(80)),
                                     StockReport("BAD", 100, "LONG TERM", long_term=Score(99))])
        store.record(at(day), 1, [StockReport("MANUAL", 100, "LONG TERM", long_term=Score(75)),
                                  StockReport("GOOD", 100, "LONG TERM", long_term=Score(100))])
        store.record(at(day), 2, [StockReport("PRIVATE", 100, "LONG TERM", long_term=Score(100))])
    store.record(at(2), None, [StockReport("GOOD", 100, "LONG TERM", long_term=Score(100))])
    days = list(pd.bdate_range("2026-11-02", "2026-12-08").date)
    md = FakeMarket({"GOOD": frame(days, .02), "BAD": frame(days, -.02),
                     "PRIVATE": frame(days, .03), "MANUAL": frame(days, .015), "NIFTY": frame(days, 0)})
    report = monthly_report(store, md, datetime(2026, 12, 1, 10, tzinfo=IST), 1)
    assert "1. GOOD" in report and "Hits 3/3" in report and "pending 1" in report
    assert "BAD" not in report and "PRIVATE" not in report
    assert "2. MANUAL" in report and "Only 2 eligible" in report
    assert "long-term 4/4 days" in report and "Unique stock/day first calls: 12" in report


def test_monthly_due_and_persistent_delivery(tmp_path):
    from stock_finder.report_delivery import ReportDelivery, latest_monthly_time

    assert latest_monthly_time(datetime(2026, 12, 1, 9, tzinfo=IST)) == datetime(2026, 11, 1, 10, tzinfo=IST)
    assert latest_monthly_time(datetime(2026, 12, 1, 10, tzinfo=IST)) == datetime(2026, 12, 1, 10, tzinfo=IST)
    path = str(tmp_path / "log.db")
    delivery = ReportDelivery(path)
    delivery.save("weekly", "2026-11-28", 1, ["a", "b"])
    delivery.advance("weekly", "2026-11-28", 1, 0)
    restarted = ReportDelivery(path)
    restarted.save("weekly", "2026-11-28", 1, ["changed"])
    assert restarted.get("weekly", "2026-11-28", 1) == (["a", "b"], 1)
    assert restarted.get("weekly", "2026-11-28", 2) is None



def test_every_request_retained_but_stock_day_counted_once(tmp_path):
    store = RecommendationLog(str(tmp_path / "log.db"))
    store.record(at(23), 1, [StockReport("ABC", 100, "LONG TERM", long_term=Score(80))])
    chosen = StockReport("ABC", 100, "LONG TERM", long_term=Score(80), pick_of_day="#1")
    store.record(at(23, 10), None, [chosen])
    store.record(at(23, 11), 1, [StockReport("ABC", 100, "LONG TERM", long_term=Score(80))])
    days = [date(2026, 11, 23), date(2026, 11, 27)]
    md = FakeMarket({"ABC": frame(days, .05), "NIFTY": frame(days, 0)})
    report = weekly_report(store, md, at(28, 10), 1)
    assert "1 hit · 0 fail" in report
    assert "3 rows · 1 first calls" in report and "2 repeat rows" in report
    assert "Model's Pick of the Day (weekly early read): 1 hit" in report
    today = todays_list(store, at(23, 12), 1)
    assert today.count("ABC") == 3 and "2 manual" in today
