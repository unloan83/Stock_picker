"""Completed calendar-month research shortlist; no orders or model changes."""
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from math import isfinite
from statistics import mean

from .engine import IST, LONG_TERM, LONG_TERM_MIN
from .performance import BENCHMARK, first_visible_call_per_day
from .store import RecommendationLog

log = logging.getLogger(__name__)
HORIZON = 5
MIN_OBSERVATIONS = 3
MIN_JUDGED = 3


def _prices(frame, cutoff):
    if frame.empty:
        return {}
    return {ts.date(): (float(row["Open"]), float(row["Close"]))
            for ts, row in frame.sort_index().iterrows() if ts.date() <= cutoff}


def _excess(day, sessions, stock, benchmark):
    dates = [d for d in sessions if d > day][:HORIZON]
    if len(dates) != HORIZON or any(d not in stock for d in dates):
        return None
    values = [stock[dates[0]][0], stock[dates[-1]][1],
              benchmark[dates[0]][0], benchmark[dates[-1]][1]]
    if not all(isfinite(v) and v > 0 for v in values):
        return None
    so, sc, bo, bc = values
    return sc / so - bc / bo


def monthly_report(store: RecommendationLog, md, now: datetime, chat_id: int | None = None) -> str:
    end = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_day = end.date() - timedelta(days=1)
    start = end.replace(year=last_day.year, month=last_day.month)
    raw = [r for r in store.between(start, end, chat_id) if r.kind == "stock"]
    rows = first_visible_call_per_day(raw)
    latest_by_symbol = {r.symbol: r for r in sorted(raw, key=lambda r: (r.ts, r.id))}
    title = f"📊 Monthly long-term shortlist · {start:%B %Y}"
    if not rows:
        return title + "\nNo manual or automated stock analyses recorded for this completed month."
    groups = defaultdict(list)
    for r in rows:
        groups[r.symbol].append(r)
    try:
        benchmark = _prices(md.daily(BENCHMARK), last_day)
    except Exception:
        log.exception("monthly benchmark unavailable")
        benchmark = {}
    sessions = sorted(benchmark)
    if not sessions:
        return title + f"\n{len(rows)} daily records; NIFTY prices unavailable. Ranking withheld."
    ranked = []
    judged_total = pending_total = 0
    for symbol, all_calls in groups.items():
        calls = [r for r in all_calls if r.long_term_score is not None
                 and isfinite(r.long_term_score) and 0 <= r.long_term_score <= 100]
        positives = [r for r in calls if LONG_TERM in r.verdict]
        if not positives:
            continue
        try:
            prices = _prices(md.daily(symbol), last_day)
        except Exception:
            log.warning("monthly prices unavailable for %s", symbol)
            prices = {}
        excess = [_excess(r.ts.astimezone(IST).date(), sessions, prices, benchmark) for r in positives]
        judged = [x for x in excess if x is not None]
        hits = sum(x > 0 for x in judged)
        judged_total += len(judged)
        pending_total += len(positives) - len(judged)
        latest = latest_by_symbol[symbol]
        if (len(calls) < MIN_OBSERVATIONS or len(judged) < MIN_JUDGED
                or latest.long_term_score is None or not isfinite(latest.long_term_score)
                or LONG_TERM not in latest.verdict
                or not LONG_TERM_MIN <= latest.long_term_score <= 100
                or hits * 2 <= len(judged) or mean(judged) <= 0):
            continue
        average = mean(r.long_term_score for r in calls)
        consistency = len(positives) / len(all_calls)
        smoothed = (hits + 1) / (len(judged) + 2)
        score = 0.50 * average + 25 * consistency + 25 * smoothed
        ranked.append((score, symbol, average, len(positives), len(all_calls), hits, len(judged),
                       len(positives) - len(judged), mean(judged), latest.long_term_score))
    ranked.sort(key=lambda x: (-x[0], x[1]))
    lines = [title, f"Recorded analyses: {len(raw)} ({sum(r.chat_id is None for r in raw)} automated, "
                    f"{sum(r.chat_id is not None for r in raw)} manual)",
             f"Unique stock/day first calls: {len(rows)} · distinct stocks: {len(groups)}",
             f"Long-term outcomes: {judged_total} judged · {pending_total} pending",
             "Research ranking only; five-session relative returns are not proof of long-term alpha.", ""]
    for i, (score, symbol, average, positive, total, hits, judged, pending, alpha, latest) in enumerate(ranked[:5], 1):
        lines += [f"{i}. {symbol} · score {score:.1f}/100",
                  f"   Model avg {average:.1f}, latest {latest:.1f} · long-term {positive}/{total} days",
                  f"   Hits {hits}/{judged} · misses {judged-hits} · pending {pending} · avg excess {alpha:+.2%}"]
    if not ranked:
        lines.append("No stock met the evidence gates; no forced recommendations.")
    elif len(ranked) < 5:
        lines.append(f"Only {len(ranked)} eligible; no forced fillers.")
    lines += ["", "Score: 50% recorded long-term model score, 25% recommendation consistency, "
              "25% smoothed hit rate. Gates: latest long-term verdict, at least 3 observed days "
              "and 3 judged long-term calls, majority hits, positive mean NIFTY excess."]
    return "\n".join(lines)
