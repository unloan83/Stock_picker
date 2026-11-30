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
