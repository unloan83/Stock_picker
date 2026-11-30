"""Historical confirmation overlay for the daily long-term shortlist.

No new symbols, orders, changes to verdicts, or use of today's unfinished daily bar.
Price-only candidates are clearly distinguished from candidates with prior logged calls.
"""
from datetime import datetime, timedelta
from math import isfinite
from statistics import mean

from .engine import IST, LONG_TERM, LONG_TERM_MIN
from .models import StockReport
from .monthly import _excess, _prices
from .performance import BENCHMARK, first_visible_call_per_day

MAX_PICKS = 3
LOOKBACK_DAYS = 60
MIN_JUDGED = 3
MAX_STALE_DAYS = 7


def _valid(x):
    return x is not None and isfinite(x) and x > 0


def select_picks(reports, md, at: datetime, store=None, chat_id: int | None = None):
    """Annotate qualifying reports in place; return ranked reports and diagnostic status."""
    for r in reports:
        if isinstance(r, StockReport):
            r.pick_of_day = None
    candidates = [r for r in reports if isinstance(r, StockReport)
                  and LONG_TERM in r.verdict and r.long_term
                  and _valid(r.price) and isfinite(r.long_term.score)
                  and LONG_TERM_MIN <= r.long_term.score <= 100]
    if not candidates:
        return [], "No current long-term verdict qualified."
    start = at.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = start.date() - timedelta(days=1)
    try:
        benchmark = _prices(md.daily(BENCHMARK), cutoff)
    except Exception:
        return [], "NIFTY history unavailable."
    dates = sorted(benchmark)
    if len(dates) < 61 or (start.date() - dates[-1]).days > MAX_STALE_DAYS:
        return [], "NIFTY history insufficient or stale."
    recent = dates[-61:]
    bc = [benchmark[day][1] for day in recent]
    if not all(_valid(x) for x in bc):
        return [], "NIFTY history invalid."
    history = {}
    if store is not None:
        try:
            records = store.between(start - timedelta(days=LOOKBACK_DAYS), start, chat_id)
            for r in first_visible_call_per_day([r for r in records if r.chat_id in (None, chat_id) and r.kind == "stock"]):
                history.setdefault(r.symbol, []).append(r)
        except Exception:
            return [], "Recommendation history unavailable; ranking withheld."
    ranked = []
    for r in candidates:
        try:
            prices = _prices(md.daily(r.symbol), cutoff)
            close = [prices[day][1] for day in recent]
            if not all(_valid(x) for x in close):
                continue
        except Exception:
            continue
        excess20 = close[-1] / close[-21] - bc[-1] / bc[-21]
        excess60 = close[-1] / close[0] - bc[-1] / bc[0]
        if excess20 <= 0 or excess60 <= 0 or close[-1] <= mean(close[-50:]):
            continue
        calls = [x for x in history.get(r.symbol, []) if LONG_TERM in x.verdict]
        outcomes = [_excess(x.ts.astimezone(IST).date(), dates, prices, benchmark) for x in calls]
        judged = [x for x in outcomes if x is not None]
        hits = sum(x > 0 for x in judged)
        misses = len(judged) - hits
        confirmed = len(judged) >= MIN_JUDGED
        # Adequate adverse history vetoes a pick, rather than being ignored.
        if confirmed and (hits <= misses or mean(judged) <= 0):
            continue
        # Even sparse, uniformly adverse evidence is a reason to wait.
        if judged and hits == 0:
            continue
        evidence = (f"record-backed, {hits} hit/{misses} miss" if confirmed else
                    f"price-history only, {len(judged)}/{MIN_JUDGED} mature logged calls"
                    f" ({hits} hit/{misses} miss)")
        detail = (f"LONG TERM · {evidence} · 20/60-session NIFTY excess "
                  f"{excess20:+.1%}/{excess60:+.1%} · above 50 DMA")
        ranked.append((confirmed, r.long_term.score, (hits + 1) / (len(judged) + 2),
                       min(excess20, excess60), r.symbol, r, detail))
    ranked.sort(key=lambda x: (-int(x[0]), -x[1], -x[2], -x[3], x[4]))
    selected = []
    for rank, row in enumerate(ranked[:MAX_PICKS], 1):
        r, detail = row[-2:]
        r.pick_of_day = f"#{rank} · {detail}"
        selected.append(r)
    status = "Historical confirmation; no forced picks." if selected else "No candidate passed historical confirmation."
    if store is None:
        status += " Dry-run preview; logged-call history not loaded."
    return selected, status


def pick_summary(selected, status):
    names = ", ".join(r.symbol for r in selected)
    return ("⭐ Model's Pick of the Day (long-term research): " + (names or "NONE")
            + "\n" + status)
