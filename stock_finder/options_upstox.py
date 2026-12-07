"""Verified Upstox Plus market-data adapter for live Options Decision Intelligence and EOD outcomes."""
from __future__ import annotations

import gzip
import json
import logging
import math
import os
import time
import urllib.parse
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import requests

from .engine import IST

log = logging.getLogger(__name__)

_UA = "StockFinder/1.0"
NIFTY_KEY = "NSE_INDEX|Nifty 50"
VIX_KEY = "NSE_INDEX|India VIX"
BASE = "https://api.upstox.com"


@dataclass(frozen=True)
class OptionContractSnapshot:
    instrument_key: str
    underlying: str
    expiry: date
    strike: float
    opt_type: str  # "CE" or "PE"
    lot_size: int
    ltp: float
    bid_price: float
    bid_qty: int
    ask_price: float
    ask_qty: int
    volume: int
    oi: float
    prev_oi: float
    delta: float
    gamma: float
    theta: float
    vega: float
    iv: float

    @property
    def spread_pct(self) -> float | None:
        if self.bid_price > 0 and self.ask_price >= self.bid_price:
            mid = 0.5 * (self.bid_price + self.ask_price)
            return ((self.ask_price - self.bid_price) / mid * 100.0) if mid > 0 else None
        return None


@dataclass(frozen=True)
class NiftyMarketSnapshot:
    as_of: datetime
    spot_price: float
    spot_open: float
    prev_close: float
    prev_high: float
    prev_low: float
    ema20: float
    ema50: float
    atr20_pct: float
    rv20_pct: float
    vix: float
    vix_prev: float
    vix_chg_pct: float
    fut_key: str | None
    fut_ltp: float | None
    fut_vwap: float | None
    fut_oi: float | None
    fut_open_oi: float | None
    fut_price_chg_pct: float | None
    fut_lot_size: int
    expiries: tuple[date, ...]
    chains: dict[date, list[OptionContractSnapshot]]
    data_fresh: bool
    stale_reason: str | None = None


def roundtrip_option_charges_inr(buy_price: float, sell_price: float, qty: int, stt_rate: float = 0.001) -> float:
    """Conservative Upstox + NSE index options round-trip statutory and brokerage cost in INR."""
    buy_val = max(0.0, buy_price) * qty
    sell_val = max(0.05, sell_price) * qty
    turnover = buy_val + sell_val
    brokerage = 40.0
    stt = stt_rate * sell_val
    exch_txn = 0.0003503 * turnover
    sebi_ipft = 0.000006 * turnover
    stamp = 0.00003 * buy_val
    gst = 0.18 * (brokerage + exch_txn + 0.000001 * turnover)
    return brokerage + stt + exch_txn + sebi_ipft + stamp + gst


class UpstoxOptionsClient:
    """Bounded-retry read-only Upstox Plus client using env UPSTOX_ACCESS_TOKEN."""

    def __init__(self, token: str | None = None, session=None) -> None:
        self._token = token or os.environ.get("UPSTOX_ACCESS_TOKEN", "")
        self._http = session or requests
        self._front_fut_cache: tuple[date, str, int] | None = None

    @property
    def configured(self) -> bool:
        return bool(self._token)

    def _get(self, path: str, params: dict | None = None, timeout: tuple[int, int] = (5, 15)) -> dict:
        if not self._token:
            raise RuntimeError("UPSTOX_ACCESS_TOKEN missing")
        hdrs = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": _UA,
        }
        url = f"{BASE}{path}"
        for attempt in range(3):
            resp = self._http.get(url, headers=hdrs, params=params, timeout=timeout)
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(0.5 * (2**attempt))
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError(f"Upstox request failed for {path}")

    def _front_nifty_future(self, today: date) -> tuple[str | None, int]:
        if self._front_fut_cache and self._front_fut_cache[0] == today:
            return self._front_fut_cache[1], self._front_fut_cache[2]
        try:
            resp = self._http.get(
                "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz",
                headers={"User-Agent": _UA},
                timeout=(5, 20),
            )
            resp.raise_for_status()
            master = json.loads(gzip.decompress(resp.content).decode("utf-8"))
            futs = [
                x
                for x in master
                if x.get("segment") == "NSE_FO" and x.get("instrument_type") == "FUT" and x.get("name") == "NIFTY"
            ]
            futs.sort(key=lambda x: int(x.get("expiry") or 0))
            if futs:
                fk = str(futs[0]["instrument_key"])
                lot = int(futs[0].get("lot_size") or 65)
                self._front_fut_cache = (today, fk, lot)
                return fk, lot
        except Exception as exc:
            log.warning("Front NIFTY future master lookup failed: %s", type(exc).__name__)
        return None, 65

    def _daily_series(self, instrument_key: str, end_day: date, days_back: int = 120) -> list[list]:
        start_day = end_day - timedelta(days=days_back)
        qik = urllib.parse.quote(instrument_key)
        data = self._get(f"/v3/historical-candle/{qik}/days/1/{end_day.isoformat()}/{start_day.isoformat()}")
        candles = data.get("data", {}).get("candles", [])
        return sorted(candles, key=lambda c: c[0])

    def _intraday_5m(self, instrument_key: str) -> list[list]:
        qik = urllib.parse.quote(instrument_key)
        data = self._get(f"/v3/historical-candle/intraday/{qik}/minutes/5")
        candles = data.get("data", {}).get("candles", [])
        return sorted(candles, key=lambda c: c[0])

    def intraday_option_ohlc(self, instrument_key: str, day: date) -> list[list]:
        """Fetch completed 5m candles for an option contract on `day` (intraday endpoint with historical fallback)."""
        qik = urllib.parse.quote(instrument_key)
        try:
            bars = self._intraday_5m(instrument_key)
            same = [b for b in bars if str(b[0]).startswith(day.isoformat())]
            if same:
                return same
        except Exception:
            pass
        try:
            data = self._get(f"/v3/historical-candle/{qik}/minutes/5/{day.isoformat()}/{day.isoformat()}")
            return sorted(data.get("data", {}).get("candles", []), key=lambda c: c[0])
        except Exception:
            return []

    def market_snapshot(self, at: datetime) -> NiftyMarketSnapshot:
        """Assemble fresh NIFTY spot, VIX, front-future VWAP/OI, and live 3-10 DTE option chains."""
        now_ist = at.astimezone(IST)
        today = now_ist.date()

        nifty_days = [c for c in self._daily_series(NIFTY_KEY, today) if str(c[0])[:10] < today.isoformat()]
        vix_days = [c for c in self._daily_series(VIX_KEY, today) if str(c[0])[:10] < today.isoformat()]
        if len(nifty_days) < 25 or len(vix_days) < 2:
            raise RuntimeError("Insufficient daily NIFTY/VIX history from Upstox")

        closes = [float(c[4]) for c in nifty_days]
        ema20 = _ema(closes, 20)
        ema50 = _ema(closes, min(50, len(closes)))
        prev_day = nifty_days[-1]
        prev_close = float(prev_day[4])
        prev_high = float(prev_day[2])
        prev_low = float(prev_day[3])

        trs = []
        for i in range(max(1, len(nifty_days) - 20), len(nifty_days)):
            hi, lo, pc = float(nifty_days[i][2]), float(nifty_days[i][3]), float(nifty_days[i - 1][4])
            trs.append(max(hi - lo, abs(hi - pc), abs(lo - pc)) / pc * 100.0)
        atr20_pct = sum(trs) / len(trs) if trs else 1.0

        log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, len(closes) - 20), len(closes))]
        if len(log_rets) > 1:
            mu = sum(log_rets) / len(log_rets)
            var = sum((r - mu) ** 2 for r in log_rets) / (len(log_rets) - 1)
            rv20_pct = math.sqrt(var * 252.0) * 100.0
        else:
            rv20_pct = 15.0

        vix_prev = float(vix_days[-1][4])
        spot_intra = self._intraday_5m(NIFTY_KEY)
        vix_intra = self._intraday_5m(VIX_KEY)
        spot_price = float(spot_intra[-1][4]) if spot_intra else prev_close
        spot_open = float(spot_intra[0][1]) if spot_intra else prev_close
        vix_now = float(vix_intra[-1][4]) if vix_intra else vix_prev
        vix_chg_pct = ((vix_now - vix_prev) / vix_prev * 100.0) if vix_prev > 0 else 0.0

        # Freshness validation: during continuous session require recent bar matching today
        data_fresh = True
        stale_reason = None
        if spot_intra:
            latest_ts = datetime.fromisoformat(str(spot_intra[-1][0])).astimezone(IST)
            if latest_ts.date() != today and now_ist.weekday() < 5 and now_ist.hour >= 9:
                data_fresh = False
                stale_reason = f"STALE_SPOT_DATE:{latest_ts.date()}"
            elif 9 <= now_ist.hour < 15 or (now_ist.hour == 15 and now_ist.minute <= 35):
                if latest_ts.date() == today and (now_ist - latest_ts).total_seconds() > 900:
                    data_fresh = False
                    stale_reason = f"STALE_SPOT_AGE:{int((now_ist - latest_ts).total_seconds())}s"
        elif now_ist.hour >= 9 and now_ist.minute >= 20 and now_ist.weekday() < 5:
            data_fresh = False
            stale_reason = "MISSING_INTRADAY_SPOT"

        # Front futures VWAP & OI buildup
        fk, fut_lot = self._front_nifty_future(today)
        fut_ltp = fut_vwap = fut_oi = fut_open_oi = fut_chg_pct = None
        if fk:
            try:
                fbars = self._intraday_5m(fk)
                if fbars:
                    tpv = sum(((float(b[2]) + float(b[3]) + float(b[4])) / 3.0) * float(b[5]) for b in fbars)
                    vol = sum(float(b[5]) for b in fbars)
                    fut_vwap = (tpv / vol) if vol > 0 else float(fbars[-1][4])
                    fut_ltp = float(fbars[-1][4])
                    fut_open_oi = float(fbars[0][6]) if len(fbars[0]) > 6 else None
                    fut_oi = float(fbars[-1][6]) if len(fbars[-1]) > 6 else None
                    fut_open_p = float(fbars[0][1])
                    fut_chg_pct = ((fut_ltp - fut_open_p) / fut_open_p * 100.0) if fut_open_p > 0 else None
            except Exception as exc:
                log.warning("Front future intraday fetch failed: %s", type(exc).__name__)

        # Active contracts & lot sizes + expiries
        cdata = self._get("/v2/option/contract", {"instrument_key": NIFTY_KEY}).get("data", [])
        lot_by_key = {str(r["instrument_key"]): int(r.get("lot_size") or fut_lot) for r in cdata}
        expiries = tuple(
            sorted(
                {
                    date.fromisoformat(str(r["expiry"]))
                    for r in cdata
                    if date.fromisoformat(str(r["expiry"])) >= today
                }
            )
        )

        # Fetch chains for earliest 2 future expiries covering DTE 1..15 (preferring 3-10 DTE)
        chains: dict[date, list[OptionContractSnapshot]] = {}
        target_exps = [e for e in expiries if 1 <= (e - today).days <= 14][:2] or list(expiries[:2])
        for exp in target_exps:
            raw_rows = self._get(
                "/v2/option/chain",
                {"instrument_key": NIFTY_KEY, "expiry_date": exp.isoformat()},
            ).get("data", [])
            parsed: list[OptionContractSnapshot] = []
            for r in raw_rows:
                strike = float(r["strike_price"])
                for side_key, opt_type in (("call_options", "CE"), ("put_options", "PE")):
                    leg = r.get(side_key) or {}
                    ik = str(leg.get("instrument_key") or "")
                    if not ik:
                        continue
                    md = leg.get("market_data") or {}
                    gk = leg.get("option_greeks") or {}
                    ltp = float(md.get("ltp") or 0.0)
                    parsed.append(
                        OptionContractSnapshot(
                            instrument_key=ik,
                            underlying="NIFTY",
                            expiry=exp,
                            strike=strike,
                            opt_type=opt_type,
                            lot_size=lot_by_key.get(ik, fut_lot),
                            ltp=ltp,
                            bid_price=float(md.get("bid_price") or 0.0),
                            bid_qty=int(md.get("bid_qty") or 0),
                            ask_price=float(md.get("ask_price") or ltp or 0.0),
                            ask_qty=int(md.get("ask_qty") or 0),
                            volume=int(md.get("volume") or 0),
                            oi=float(md.get("oi") or 0.0),
                            prev_oi=float(md.get("prev_oi") or 0.0),
                            delta=float(gk.get("delta") or 0.0),
                            gamma=float(gk.get("gamma") or 0.0),
                            theta=float(gk.get("theta") or 0.0),
                            vega=float(gk.get("vega") or 0.0),
                            iv=float(gk.get("iv") or 0.0),
                        )
                    )
            chains[exp] = parsed

        return NiftyMarketSnapshot(
            as_of=now_ist,
            spot_price=spot_price,
            spot_open=spot_open,
            prev_close=prev_close,
            prev_high=prev_high,
            prev_low=prev_low,
            ema20=ema20,
            ema50=ema50,
            atr20_pct=atr20_pct,
            rv20_pct=rv20_pct,
            vix=vix_now,
            vix_prev=vix_prev,
            vix_chg_pct=vix_chg_pct,
            fut_key=fk,
            fut_ltp=fut_ltp,
            fut_vwap=fut_vwap,
            fut_oi=fut_oi,
            fut_open_oi=fut_open_oi,
            fut_price_chg_pct=fut_chg_pct,
            fut_lot_size=fut_lot,
            expiries=expiries,
            chains=chains,
            data_fresh=data_fresh,
            stale_reason=stale_reason,
        )


def _ema(values: list[float], period: int) -> float:
    alpha = 2.0 / (period + 1)
    val = values[0]
    for x in values[1:]:
        val = alpha * x + (1.0 - alpha) * val
    return val
