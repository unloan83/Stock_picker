"""Credible free expert options discovery reusing Stock_picker web_picks RSS patterns."""
from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlparse
from xml.etree import ElementTree as ET

import requests

from .engine import IST
from .options_store import make_call_uid

log = logging.getLogger(__name__)

_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

# Credible free RSS / brokerage / financial media discovery hosts aligned with web_picks.py.
ALLOWED_OPTION_HOSTS = {
    "hdfcsky.com": "HDFC Sky",
    "hdfcsec.com": "HDFC Securities",
    "moneycontrol.com": "Moneycontrol",
    "economictimes.indiatimes.com": "The Economic Times",
    "livemint.com": "Mint",
    "business-standard.com": "Business Standard",
    "cnbctv18.com": "CNBC-TV18",
    "ndtvprofit.com": "NDTV Profit",
    "upstox.com": "Upstox",
    "icicidirect.com": "ICICI Direct",
    "motilaloswal.com": "Motilal Oswal",
    "5paisa.com": "5paisa",
    "angelone.in": "Angel One",
    "sharekhan.com": "Sharekhan",
}

HDFC_SKY_URLS = (
    "https://www.hdfcsky.com/research",
    "https://hdfcsky.com/research/derivatives-recommendations",
    "https://hdfcsky.com/research/derivatives-recommendations/options",
)

_GN_QUERIES = (
    "site:hdfcsky.com/research/derivatives-recommendations/options when:4d",
    "(site:moneycontrol.com OR site:livemint.com OR site:upstox.com OR site:icicidirect.com) "
    '("Call Option" OR "Put Option" OR "Options Strategy" OR "Buy Nifty") ("Target" OR "Stop Loss") when:2d',
)

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_PAYWALL_MARKERS = (
    "unlock access to all exclusives with etprime",
    "subscribe to moneycontrol pro",
    "this is a subscriber-only story",
    "enter self mobile no",  # only treated as blocked if reco fields themselves are masked
)


@dataclass(frozen=True)
class ExpertOptionCall:
    call_uid: str
    publisher: str
    expert: str
    source_url: str
    published_at: datetime
    underlying: str
    opt_type: str  # "CE" or "PE"
    strike: float
    expiry: date
    entry_price: float
    target: float
    stop_loss: float
    rationale: str


@dataclass(frozen=True)
class RejectedOptionCandidate:
    publisher: str
    source_url: str
    title: str
    reason: str


@dataclass(frozen=True)
class ConsolidationGroup:
    underlying: str
    direction: str  # "BULLISH_CE" or "BEARISH_PE"
    calls: tuple[ExpertOptionCall, ...]
    independent_sources: int
    status: str  # "CONSENSUS", "DISAGREEMENT", "EMERGING_SINGLE"


def _parse_date_dmy(text: str) -> date | None:
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{2,4})", text.strip())
    if not m:
        return None
    day_i = int(m.group(1))
    mon_i = _MONTHS.get(m.group(2).lower()[:4] if m.group(2).lower().startswith("sept") else m.group(2).lower()[:3])
    year_i = int(m.group(3))
    if year_i < 100:
        year_i += 2000
    if not mon_i:
        return None
    try:
        return date(year_i, mon_i, day_i)
    except ValueError:
        return None


def _parse_hdfc_fullname(full_name: str) -> tuple[str, date | None, float | None, str | None]:
    """Parse HDFC Sky fullName e.g. 'Nifty • 08 Dec 2026 • 25750 • Call'."""
    parts = [p.strip() for p in re.split(r"[•|]", full_name) if p.strip()]
    if len(parts) < 4:
        return "", None, None, None
    underlying = re.sub(r"[^A-Z0-9]", "", parts[0].upper())
    exp = _parse_date_dmy(parts[1])
    try:
        strike = float(parts[2].replace(",", ""))
    except ValueError:
        strike = None
    side_raw = parts[3].upper()
    if "CALL" in side_raw or side_raw == "CE":
        opt_type = "CE"
    elif "PUT" in side_raw or side_raw == "PE":
        opt_type = "PE"
    else:
        opt_type = None
    return underlying, exp, strike, opt_type


def _extract_next_f_payload(html_text: str) -> str:
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html_text, re.S)
    out: list[str] = []
    for ch in chunks:
        try:
            out.append(json.loads(f'"{ch}"'))
        except Exception:
            out.append(ch)
    return "\n".join(out)


def _extract_hdfc_detail_rationale(html_text: str) -> tuple[str, str, datetime | None]:
    """Return (expert_name, status_and_rationale, exact_call_open_ts) from HDFC Sky detail HTML."""
    expert = "HDFC Securities Research"
    if "Devarsh Vakil" in html_text:
        expert = "Devarsh Vakil (HDFC Securities)"
    clean = re.sub(r"<[^>]+>", " ", html_text)
    clean = re.sub(r"\s+", " ", clean)
    m_open = re.search(
        r"Call\s+Open\s+(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\s+(\d{2,4})\s+(\d{1,2}):(\d{2}):(\d{2})",
        clean,
        re.I,
    )
    pub_dt: datetime | None = None
    if m_open:
        d = _parse_date_dmy(f"{m_open.group(1)} {m_open.group(2)} {m_open.group(3)}")
        if d is not None:
            hh, mm, ss = int(m_open.group(4)), int(m_open.group(5)), int(m_open.group(6))
            pub_dt = datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=IST)
    m_type = re.search(r"Research Type\s*</[^>]+>\s*<[^>]+>\s*([^<]+)", html_text, re.I)
    m_pick = re.search(r'"statusLabel"\s*:\s*"([^"]+)"', html_text)
    pieces = []
    if m_pick:
        pieces.append(m_pick.group(1).strip())
    if m_type:
        pieces.append(f"Research Type: {m_type.group(1).strip()}")
    rationale = "; ".join(pieces) if pieces else "HDFC Sky Derivatives Momentum/Option Research"
    return expert, rationale, pub_dt


def parse_hdfc_sky_html(
    html_text: str,
    page_url: str,
    as_of: date,
    max_age_days: int = 3,
    seen_uids: set[str] | None = None,
) -> tuple[list[ExpertOptionCall], list[RejectedOptionCandidate]]:
    """Parse structured option calls embedded in HDFC Sky Next.js flight payload."""
    seen = seen_uids if seen_uids is not None else set()
    accepted: list[ExpertOptionCall] = []
    rejected: list[RejectedOptionCandidate] = []
    payload = _extract_next_f_payload(html_text)
    raw_objs = re.findall(r'\{"stockName":[^}]+\}', payload)

    for raw in raw_objs:
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if item.get("duration") != "option":
            continue
        full_name = str(item.get("fullName") or "")
        link_path = str(item.get("permalink") or "")
        url = ("https://hdfcsky.com" + link_path) if link_path.startswith("/") else (link_path or page_url)
        status = str(item.get("stockStatus") or "").strip().lower()
        side = str(item.get("recommendation") or "").strip().lower()
        if side != "buy":
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, "NON_BUY_DIRECTION"))
            continue
        if status and status != "open":
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, f"CLOSED_CALL:{status}"))
            continue
        underlying, exp, strike, opt_type = _parse_hdfc_fullname(full_name)
        if not underlying:
            underlying = re.sub(r"[^A-Z0-9]", "", str(item.get("stockName") or "").upper())
        if not underlying or exp is None or strike is None or opt_type not in {"CE", "PE"}:
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, "INCOMPLETE_OPTION_PARAMS"))
            continue
        if exp < as_of:
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, "EXPIRED_CONTRACT"))
            continue
        pub_date = _parse_date_dmy(str(item.get("date") or ""))
        if pub_date is None or (as_of - pub_date).days > max_age_days or pub_date > as_of:
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, "STALE_PUBLICATION"))
            continue
        try:
            entry = float(str(item.get("recoPrice")).replace(",", ""))
            target = float(str(item.get("targetPrice")).replace(",", ""))
            sl = float(str(item.get("stopLoss")).replace(",", ""))
        except (TypeError, ValueError):
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, "INCOMPLETE_OPTION_PARAMS"))
            continue
        if not (entry > 0 and sl > 0 and sl < entry and target > entry):
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, "INVALID_PRICE_LEVELS"))
            continue
        uid = make_call_uid("HDFC Sky", underlying, exp.isoformat(), strike, opt_type, pub_date.isoformat())
        if uid in seen:
            rejected.append(RejectedOptionCandidate("HDFC Sky", url, full_name, "DUPLICATE_CALL"))
            continue
        seen.add(uid)
        pub_at = datetime(pub_date.year, pub_date.month, pub_date.day, 9, 15, tzinfo=IST)
        label = str(item.get("statusLabel") or "Options Momentum Pick").strip()
        accepted.append(
            ExpertOptionCall(
                call_uid=uid,
                publisher="HDFC Sky",
                expert="HDFC Securities Research",
                source_url=url,
                published_at=pub_at,
                underlying=underlying,
                opt_type=opt_type,
                strike=strike,
                expiry=exp,
                entry_price=entry,
                target=target,
                stop_loss=sl,
                rationale=label,
            )
        )
    return accepted, rejected


def extract_option_call_from_text(
    text: str,
    publisher: str,
    source_url: str,
    published_at: datetime,
    as_of: date,
) -> tuple[ExpertOptionCall | None, str | None]:
    """Deterministically extract an explicit option-buy call from plain article/RSS text without guessing."""
    lower = text.lower()
    if any(m in lower for m in _PAYWALL_MARKERS[:3]) or "xxxx" in lower:
        return None, "PAYWALLED_OR_MASKED"

    if (as_of - published_at.astimezone(IST).date()).days > 2:
        return None, "STALE_PUBLICATION"

    # Require explicit option contract tuple: UNDERLYING + (EXPIRY)? + STRIKE + CE|PE|CALL|PUT
    m_contract = re.search(
        r"\b(NIFTY|BANKNIFTY|FINNIFTY|MIDCPNIFTY|SENSEX|[A-Z]{2,12})\s+"
        r"(?:(\d{1,2}\s+[A-Za-z]{3,9}(?:\s+\d{2,4})?)\s+)?"
        r"(\d{3,6}(?:\.\d+)?)\s*(CE|PE|CALL|PUT)\b",
        text,
        re.I,
    )
    if not m_contract:
        if "fut" in lower or "futures" in lower:
            return None, "FUTURES_ONLY"
        return None, "INCOMPLETE_OPTION_PARAMS"

    if not re.search(r"\bBUY\b", text, re.I):
        return None, "NON_BUY_DIRECTION"

    underlying = m_contract.group(1).upper()
    exp_text = m_contract.group(2)
    exp = _parse_date_dmy(exp_text) if exp_text else None
    if exp is None:
        return None, "INCOMPLETE_OPTION_PARAMS"
    if exp < as_of:
        return None, "EXPIRED_CONTRACT"

    strike = float(m_contract.group(3))
    side_raw = m_contract.group(4).upper()
    opt_type = "CE" if side_raw in {"CE", "CALL"} else "PE"

    m_entry = re.search(
        r"(?:buy\s+(?:at|near|around|above)?|entry(?:\s+price)?|open\s+price|cmp|around|\bat\b)"
        r"\s*[:₹Rs.\s]*(\d+(?:,\d+)*(?:\.\d+)?)",
        text,
        re.I,
    )
    m_target = re.search(r"(?:target(?:\s+price)?|tgt)\s*[:₹Rs.\s]*(\d+(?:,\d+)*(?:\.\d+)?)", text, re.I)
    m_sl = re.search(r"(?:stop[\s-]*loss|sl)\s*[:₹Rs.\s]*(\d+(?:,\d+)*(?:\.\d+)?)", text, re.I)
    if not (m_entry and m_target and m_sl):
        return None, "INCOMPLETE_OPTION_PARAMS"

    entry = float(m_entry.group(1).replace(",", ""))
    target = float(m_target.group(1).replace(",", ""))
    sl = float(m_sl.group(1).replace(",", ""))
    if not (entry > 0 and sl > 0 and sl < entry and target > entry):
        return None, "INVALID_PRICE_LEVELS"

    m_exp = re.search(r"(?:by|from|analyst|expert)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})", text)
    expert = m_exp.group(1) if m_exp else f"{publisher} Research"
    pub_day_s = published_at.astimezone(IST).date().isoformat()
    uid = make_call_uid(publisher, underlying, exp.isoformat(), strike, opt_type, pub_day_s)
    return (
        ExpertOptionCall(
            call_uid=uid,
            publisher=publisher,
            expert=expert,
            source_url=source_url,
            published_at=published_at.astimezone(IST),
            underlying=underlying,
            opt_type=opt_type,
            strike=strike,
            expiry=exp,
            entry_price=entry,
            target=target,
            stop_loss=sl,
            rationale="Extracted explicit option call from verified source text",
        ),
        None,
    )


def _gn_search_url(query: str) -> str:
    return "https://news.google.com/rss/search?" + urlencode({"q": query, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"})


def collect_expert_option_calls(
    as_of: date,
    session=None,
    fetch_hdfc_details: bool = True,
) -> tuple[list[ExpertOptionCall], list[RejectedOptionCandidate], list[str], list[str]]:
    """Collect, verify, deduplicate, and filter current expert options recommendations."""
    http = session or requests
    accepted: list[ExpertOptionCall] = []
    rejected: list[RejectedOptionCandidate] = []
    checked_sources: list[str] = []
    failed_sources: list[str] = []
    seen_uids: set[str] = set()

    # 1. Structured brokerage SSR feeds (HDFC Sky Derivatives & Options)
    def _fetch(url: str) -> str:
        resp = http.get(url, headers={"User-Agent": _UA}, timeout=(5, 12))
        resp.raise_for_status()
        return resp.text

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {pool.submit(_fetch, u): u for u in HDFC_SKY_URLS}
        for job in as_completed(jobs):
            u = jobs[job]
            try:
                html_text = job.result()
                checked_sources.append(u)
                acc, rej = parse_hdfc_sky_html(html_text, u, as_of, seen_uids=seen_uids)
                accepted.extend(acc)
                rejected.extend(rej)
            except Exception as exc:
                log.warning("Options source %s failed: %s", u, type(exc).__name__)
                failed_sources.append(u)

    # Enrich HDFC Sky open calls with analyst attribution / detail page verification
    if fetch_hdfc_details and accepted:
        enriched: list[ExpertOptionCall] = []
        for call in accepted:
            if call.publisher == "HDFC Sky" and call.source_url.startswith("https://hdfcsky.com/"):
                try:
                    detail_html = _fetch(call.source_url)
                    expert, extra_rat, exact_pub_dt = _extract_hdfc_detail_rationale(detail_html)
                    enriched.append(
                        ExpertOptionCall(
                            **{
                                **call.__dict__,
                                "expert": expert,
                                "published_at": exact_pub_dt or call.published_at,
                                "rationale": f"{call.rationale}; {extra_rat}",
                            }
                        )
                    )
                    continue
                except Exception:
                    pass
            enriched.append(call)
        accepted = enriched

    # 2. Google News RSS discovery across allowed credible hosts (web_picks.py pattern)
    for query in _GN_QUERIES:
        gn_url = _gn_search_url(query)
        try:
            resp = http.get(gn_url, headers={"User-Agent": "StockFinder/1.0"}, timeout=(5, 12))
            resp.raise_for_status()
            checked_sources.append(f"GoogleNews:{query[:35]}")
            root = ET.fromstring(resp.content)
        except Exception as exc:
            log.warning("Google News options query failed: %s", type(exc).__name__)
            failed_sources.append(f"GoogleNews:{query[:35]}")
            continue

        for item in root.findall("./channel/item")[:30]:
            src_el = item.find("source")
            src_url = src_el.get("url", "") if src_el is not None else ""
            host = (urlparse(src_url).hostname or "").lower().removeprefix("www.")
            if host not in ALLOWED_OPTION_HOSTS:
                continue
            pub_name = ALLOWED_OPTION_HOSTS[host]
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = re.sub(r"<[^>]+>", " ", (item.findtext("description") or "")).strip()
            try:
                pub_dt = parsedate_to_datetime(item.findtext("pubDate") or "").astimezone(IST)
            except (TypeError, ValueError, OverflowError):
                rejected.append(RejectedOptionCandidate(pub_name, link, title, "UNVERIFIABLE_TIMESTAMP"))
                continue
            combined = f"{title}. {desc}"
            call, err = extract_option_call_from_text(combined, pub_name, link, pub_dt, as_of)
            if err or call is None:
                rejected.append(RejectedOptionCandidate(pub_name, link, title, err or "INCOMPLETE_OPTION_PARAMS"))
                continue
            if call.call_uid in seen_uids:
                rejected.append(RejectedOptionCandidate(pub_name, link, title, "DUPLICATE_CALL"))
                continue
            seen_uids.add(call.call_uid)
            accepted.append(call)

    accepted.sort(key=lambda c: (c.underlying != "NIFTY", -c.published_at.timestamp(), c.strike))
    return accepted, rejected, checked_sources, failed_sources


def consolidate_expert_calls(calls: list[ExpertOptionCall]) -> list[ConsolidationGroup]:
    """Group independent expert recommendations into consensus, disagreement, and emerging items."""
    by_underlying: dict[str, list[ExpertOptionCall]] = {}
    for c in calls:
        by_underlying.setdefault(c.underlying, []).append(c)

    groups: list[ConsolidationGroup] = []
    for underlying, items in sorted(by_underlying.items()):
        directions = {("BULLISH_CE" if c.opt_type == "CE" else "BEARISH_PE") for c in items}
        if len(directions) > 1:
            # Explicit disagreement between CE and PE across independent views
            for direction in sorted(directions):
                subset = [c for c in items if ("BULLISH_CE" if c.opt_type == "CE" else "BEARISH_PE") == direction]
                groups.append(
                    ConsolidationGroup(
                        underlying=underlying,
                        direction=direction,
                        calls=tuple(subset),
                        independent_sources=len({(c.publisher, c.expert) for c in subset}),
                        status="DISAGREEMENT",
                    )
                )
        else:
            direction = next(iter(directions))
            n_indep = len({(c.publisher, c.expert) for c in items})
            status = "CONSENSUS" if n_indep >= 2 else "EMERGING_SINGLE"
            groups.append(
                ConsolidationGroup(
                    underlying=underlying,
                    direction=direction,
                    calls=tuple(items),
                    independent_sources=n_indep,
                    status=status,
                )
            )
    return groups
