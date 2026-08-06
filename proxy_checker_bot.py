#!/usr/bin/env python3
"""Telegram Bot - Proxy Checker: tests HTTP/SOCKS4/SOCKS5 proxies."""

import asyncio
import os
import re
import tempfile
import traceback

import aiohttp
from aiohttp_socks import ProxyConnector, ProxyType
from telegram import Update
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes

# ── CONFIG ──────────────────────────────────────────────────────────
BOT_TOKEN = os.environ["BOT_TOKEN"]
TEST_URL  = "http://httpbin.org/ip"
TIMEOUT   = aiohttp.ClientTimeout(total=12)
MAX_CONCURRENT = 20
MAX_PROXIES = 10000
LOG_CHANNEL = None
# ─────────────────────────────────────────────────────────────────────

PROXY_RE = re.compile(
    r"^(?:(?P<proto>https?|socks4|socks5)://)?(?P<host>[^:\s]+):(?P<port>\d+)$",
    re.IGNORECASE,
)

PROTO_MAP = {
    "http":   ProxyType.HTTP,
    "https":  ProxyType.HTTP,
    "socks4": ProxyType.SOCKS4,
    "socks5": ProxyType.SOCKS5,
}


def parse_proxy(raw: str) -> tuple[str, int, ProxyType] | None:
    m = PROXY_RE.match(raw.strip())
    if not m:
        return None
    host = m.group("host")
    port = int(m.group("port"))
    proto = (m.group("proto") or "http").lower()
    ptype = PROTO_MAP.get(proto)
    if ptype is None:
        return None
    return (host, port, ptype)


async def check_one(session: aiohttp.ClientSession, proxy_str: str) -> tuple[bool, str]:
    parsed = parse_proxy(proxy_str)
    if parsed is None:
        return (False, proxy_str)

    host, port, ptype = parsed
    proxy_url = f"{ptype.name.lower()}://{host}:{port}"
    connector = ProxyConnector.from_url(proxy_url)

    try:
        async with aiohttp.ClientSession(connector=connector, timeout=TIMEOUT) as sess:
            async with sess.get(TEST_URL) as resp:
                await resp.text()
        return (True, proxy_str)
    except Exception:
        return (False, proxy_str)


def _progress_bar(pct: float, width: int = 15) -> str:
    filled = int(width * pct / 100)
    bar = "█" * filled + "▌" * (1 if pct < 100 and filled < width else 0)
    empty = "·" * max(0, width - filled - (1 if pct < 100 and filled < width else 0))
    return f"[{bar}{empty}] {pct:.0f}%"


async def run_proxy_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        await update.message.reply_text("No proxies found in your message.")
        return

    if len(lines) > MAX_PROXIES:
        await update.message.reply_text(f"Max {MAX_PROXIES} proxies at a time, please.")
        return

    total = len(lines)
    msg = await update.message.reply_text(
        f"Testing {total} proxies...\n{_progress_bar(0)}", parse_mode="HTML"
    )

    sem = asyncio.Semaphore(MAX_CONCURRENT)
    results = [None] * total
    completed = 0
    last_update = 0

    async def limited_check(idx: int, proxy: str) -> None:
        nonlocal completed, last_update
        async with sem:
            results[idx] = await check_one(None, proxy)
        completed += 1
        pct = completed / total * 100
        if pct - last_update >= 3 or completed == total:
            last_update = pct
            try:
                await msg.edit_text(
                    f"Testing {total} proxies...\n{_progress_bar(pct)}", parse_mode="HTML"
                )
            except Exception:
                pass

    await asyncio.gather(*[limited_check(i, p) for i, p in enumerate(lines)])

    working = [proxy for ok, proxy in results if ok]
    dead = total - len(working)

    summary = f"<b>Results:</b> {len(working)} working / {dead} dead\n\n"

    if not working:
        await msg.edit_text(summary + "No working proxies found.", parse_mode="HTML")
        return

    working_text = "\n".join(working)
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as tmp:
        tmp.write(working_text)
        tmp_path = tmp.name

    try:
        await msg.edit_text(
            summary + f"Sending {len(working)} working proxies...", parse_mode="HTML"
        )
        await update.message.reply_document(
            document=open(tmp_path, "rb"),
            filename=f"working_proxies_{len(working)}.txt",
            caption=f"{len(working)} working proxies out of {total}",
        )
    finally:
        os.unlink(tmp_path)


async def check_proxies(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text.strip()

    if text.startswith("/check") and len(text.split()) == 1:
        await update.message.reply_text(
            "Send me a list of proxies to check, one per line:\n\n"
            "<code>http://1.2.3.4:8080</code>\n"
            "<code>socks5://5.6.7.8:1080</code>\n"
            "<code>9.10.11.12:3128</code>  (defaults to HTTP)\n\n"
            "Or just paste a list directly.",
            parse_mode="HTML",
        )
        return

    if text.startswith("/check"):
        text = text[len("/check"):].strip()

    await run_proxy_check(update, ctx, text)


async def start_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Proxy Checker Bot\n\n"
        "Send me a list of proxies (one per line) and I'll test them.\n\n"
        "<b>Supported formats:</b>\n"
        "• <code>host:port</code> (default HTTP)\n"
        "• <code>http://host:port</code>\n"
        "• <code>socks4://host:port</code>\n"
        "• <code>socks5://host:port</code>\n\n"
        "Commands: /start  /check  /setlog",
        parse_mode="HTML",
    )


async def setlog_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    ctx.bot_data["log_channel"] = chat_id
    await update.message.reply_text(
        f"Log channel set to <code>{chat_id}</code>. Errors will be sent here.",
        parse_mode="HTML",
    )


async def log_error(ctx: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    log_id = ctx.bot_data.get("log_channel") or LOG_CHANNEL
    if log_id:
        try:
            await ctx.bot.send_message(
                log_id, f"<b>Error:</b>\n<pre>{text[:3500]}</pre>", parse_mode="HTML"
            )
        except Exception:
            pass


async def error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    tb = traceback.format_exc()
    print(f"ERROR:\n{tb}")
    await log_error(ctx, tb)


async def handle_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    text = update.message.text.strip()
    if PROXY_RE.match(text.splitlines()[0]):
        await check_proxies(update, ctx)
    else:
        await update.message.reply_text(
            "Send me proxies to check (one per line), or use /check for help."
        )


async def handle_file(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    doc = update.message.document
    if not doc.file_name.endswith(".txt"):
        await update.message.reply_text("Please send a .txt file with proxies (one per line).")
        return

    msg = await update.message.reply_text("Downloading file...")
    file = await ctx.bot.get_file(doc.file_id)

    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tmp:
        await file.download_to_drive(tmp.name)
        tmp_path = tmp.name

    try:
        with open(tmp_path, "r") as f:
            content = f.read()
        os.unlink(tmp_path)

        await msg.delete()
        await run_proxy_check(update, ctx, content)
    except Exception as e:
        await msg.edit_text(f"Error reading file: {e}")


def main():
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("check", check_proxies))
    app.add_handler(CommandHandler("setlog", setlog_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.Document.TEXT, handle_file))
    app.add_error_handler(error_handler)

    print("Bot is running...")
    app.run_polling()


if __name__ == "__main__":
    main()
