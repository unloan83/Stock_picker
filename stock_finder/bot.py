"""Telegram bot: send a list of NSE stocks/options, get a verdict with its drivers for each."""

import asyncio
import logging
import os
from datetime import datetime, time, timedelta

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from .data import FreeMarketData
from .engine import IST, analyse_all, now_ist
from .formatter import format_reply, split_text
from .parser import parse_message
from .performance import todays_list, weekly_report
from .monthly import monthly_report
from .model_picks import select_picks
from .report_delivery import ReportDelivery, latest_monthly_time
from .resolver import SymbolResolver
from .store import RecommendationLog

log = logging.getLogger(__name__)

HELP = (
    "Send NSE stocks (symbol or company name) and options, separated by commas or new lines:\n"
    "  RELIANCE, Tata Steel, hdfc bank\n"
    "  TCS INFY WIPRO   (exact symbols may share a line)\n"
    "  NIFTY 25000 CE\n"
    "  BANKNIFTY 52000 PE 27NOV   (expiry optional; nearest by default)\n\n"
    "Each stock gets LONG TERM / INTRADAY LONG|SHORT / NOT RECOMMENDED.\n"
    "Each option gets BUY / AVOID for an option buyer.\n"
    "Each reply shows the key parameters behind the verdict: value, target and points.\n"
    "Intraday signals need market data after 09:15 IST; best used 09:30-10:00.\n\n"
    "Every request is recorded. Commands:\n"
    "  /today   what was recorded today\n"
    "  /report  this week; /report last or /report YYYY-MM-DD (Saturday) for recovery\n"
    "  /monthly  previous completed month's top-five research shortlist\n"
    "  /picks   stock names discovered from websites today"
)
MAX_ITEMS = 25
REPORT_WEEKDAY = 5  # Saturday (Monday = 0)
REPORT_TIME = time(10, 0)


def allowed_chat_ids() -> set[int]:
    raw = os.environ.get("ALLOWED_CHAT_IDS", "")
    return {int(x) for x in raw.replace(" ", "").split(",") if x}


def is_allowed(chat_id: int, allowed: set[int]) -> bool:
    return chat_id in allowed


async def _guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    if chat is None or update.effective_message is None:
        return False
    if is_allowed(chat.id, context.bot_data["allowed"]):
        return True
    log.warning("rejected chat %s", chat.id)
    await update.effective_message.reply_text(
        f"Not authorised. Add this chat id to ALLOWED_CHAT_IDS: {chat.id}")
    return False


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _guard(update, context):
        await update.effective_message.reply_text(HELP)  # type: ignore[union-attr]


async def _reply_long(update: Update, text: str) -> None:
    for part in split_text(text):
        await update.effective_message.reply_text(part)  # type: ignore[union-attr]


def latest_weekly_time(now: datetime) -> datetime:
    day = now.date() - timedelta(days=(now.weekday() - REPORT_WEEKDAY) % 7)
    due = datetime.combine(day, REPORT_TIME, tzinfo=IST)
    return due if due <= now else due - timedelta(days=7)


async def report_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard(update, context):
        return
    now = now_ist()
    cutoff = now
    if context.args:
        try:
            if len(context.args) != 1:
                raise ValueError
            arg = context.args[0]
            cutoff = (latest_weekly_time(now) if arg == "last" else
                      datetime.combine(datetime.strptime(arg, "%Y-%m-%d").date(), REPORT_TIME, tzinfo=IST))
            if cutoff.weekday() != REPORT_WEEKDAY or cutoff > now:
                raise ValueError
        except ValueError:
            await _reply_long(update, "Use /report, /report last or /report YYYY-MM-DD (past Saturday).")
            return
    await update.effective_message.reply_text("Checking recorded recommendations…")
    text = await asyncio.to_thread(weekly_report, context.bot_data["log"], context.bot_data["md"],
                                   cutoff, update.effective_chat.id, cutoff.date() < now.date())
    await _reply_long(update, text)


async def monthly_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard(update, context):
        return
    text = await asyncio.to_thread(monthly_report, context.bot_data["log"], context.bot_data["md"],
                                   now_ist(), update.effective_chat.id)
    await _reply_long(update, text)


async def today_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard(update, context):
        return
    text = todays_list(context.bot_data["log"], now_ist(), update.effective_chat.id)  # type: ignore[union-attr]
    await _reply_long(update, text)


async def picks_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard(update, context):
        return
    from .daily_picks import previous_text

    text = await asyncio.to_thread(previous_text, now_ist().date(), context.bot_data["log"].path,
                                   context.bot_data["resolver"])
    await _reply_long(update, text)


def next_report_time(now: datetime) -> datetime:
    """Next Saturday 10:00 IST strictly after `now`."""
    days = (REPORT_WEEKDAY - now.weekday()) % 7
    candidate = datetime.combine(now.date() + timedelta(days=days), REPORT_TIME, tzinfo=IST)
    return candidate if candidate > now else candidate + timedelta(days=7)


async def weekly_report_loop(app: Application) -> None:
    store, md = app.bot_data["log"], app.bot_data["md"]
    delivery = ReportDelivery(store.path)
    while True:
        now = now_ist()
        periods = [("weekly", latest_weekly_time(now)), ("monthly", latest_monthly_time(now))]
        for kind, due in periods:
            period = due.date().isoformat()
            for chat_id in sorted(app.bot_data["allowed"]):
                try:
                    saved = delivery.get(kind, period, chat_id)
                    if saved is None:
                        if kind == "weekly":
                            text = await asyncio.to_thread(weekly_report, store, md, due, chat_id,
                                                           due.date() < now.date())
                        else:
                            text = await asyncio.to_thread(monthly_report, store, md, due, chat_id)
                        delivery.save(kind, period, chat_id, split_text(text))
                        saved = delivery.get(kind, period, chat_id)
                    if saved is None:
                        raise RuntimeError("report snapshot missing")
                    parts, next_part = saved
                    for index in range(next_part, len(parts)):
                        await app.bot.send_message(chat_id, parts[index])
                        delivery.advance(kind, period, chat_id, index)
                except Exception:
                    log.error("%s report delivery failed; will retry", kind)
        await asyncio.sleep(60)


async def _post_init(app: Application) -> None:
    # A plain asyncio task: PTB's create_task warns when called before the app is running. Keep a reference so the
    # task is not garbage-collected.
    app.bot_data["weekly_report_task"] = asyncio.get_running_loop().create_task(weekly_report_loop(app))


async def analyse_msg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _guard(update, context):
        return
    message = update.effective_message
    assert message is not None and message.text is not None
    requests, unknown = parse_message(message.text)
    if not requests:
        await message.reply_text("No symbols found.\n\n" + HELP)
        return
    if len(requests) > MAX_ITEMS:
        await message.reply_text(f"Analysing the first {MAX_ITEMS} of {len(requests)} items.")
        requests = requests[:MAX_ITEMS]

    await message.reply_text(f"Analysing {len(requests)} item(s)…")
    at = now_ist()
    reports = await asyncio.to_thread(analyse_all, context.bot_data["md"], context.bot_data["resolver"],
                                    requests, at.date())
    # The manual batch uses the same historical gates. Its ranking is explicitly
    # batch-scoped, not a replacement for the immutable scheduled daily shortlist.
    try:
        selected, _ = await asyncio.to_thread(select_picks, reports, context.bot_data["md"],
                                              at, context.bot_data["log"], message.chat_id)
        for report in selected:
            report.pick_of_day = "manual-request candidate · " + report.pick_of_day
    except Exception:
        log.exception("manual historical confirmation failed; recording base verdicts")
        for report in reports:
            if hasattr(report, "pick_of_day"):
                report.pick_of_day = None
    try:
        context.bot_data["log"].record(at, message.chat_id, reports)
    except Exception:
        log.exception("could not log recommendations")
        await message.reply_text("Recommendation recording failed; analysis not sent. Please retry.")
        return
    for text in format_reply(reports, unknown, at):
        await message.reply_text(text)


def build_app(token: str) -> Application:
    app = Application.builder().token(token).post_init(_post_init).build()
    app.bot_data["allowed"] = allowed_chat_ids()
    app.bot_data["md"] = FreeMarketData()
    app.bot_data["resolver"] = SymbolResolver(os.environ.get("NSE_LIST_CACHE", "nse_equity_list.csv"))
    app.bot_data["log"] = RecommendationLog(os.environ.get("STOCK_FINDER_DB", "stock_finder.db"))
    app.add_handler(CommandHandler(["start", "help"], help_cmd))
    app.add_handler(CommandHandler("report", report_cmd))
    app.add_handler(CommandHandler("monthly", monthly_cmd))
    app.add_handler(CommandHandler("today", today_cmd))
    app.add_handler(CommandHandler("picks", picks_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, analyse_msg))
    return app


def run() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set")
    if not allowed_chat_ids():
        log.warning("ALLOWED_CHAT_IDS is empty: every chat will be refused (the reply shows its chat id)")
    build_app(token).run_polling(allowed_updates=Update.ALL_TYPES)
