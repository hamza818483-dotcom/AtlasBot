"""
auto_module.py — Chorcha /auto scraping for Atlas Practice Bot (@atlasprepbot).

Port of QuizBot's handle_auto_command / handle_chorchatoken_command
(app.py) to python-telegram-bot handlers. Engine: atlas_autoscrape.py
(Playwright click-path, eye reveal, ব্যাখ্যা expand, click-cache/link-map)
+ atlas_mhtml.py DOM parse -> CSV per run. Storage: auto_storage.py
(D1 primary, local JSON fallback). Token: saved token first,
CHORCHA_TOKEN env fallback; owner refreshes via /chorchatoken.

Commands (owner-only):
  /auto ...        click-path lines; ---/*** separate runs; Old>New
                   shorthand; লেখা=link save-only; input:25; quoted commas
  /chorchatoken    save Chorcha session token (message deleted, no echo)
  /cancel          also cancels a running /auto (wired in bot.py)
Errors go to the existing /error log via bot.log_error.
"""
import os
import re
import time
import html as html_lib
import asyncio
import logging
import unicodedata
from datetime import datetime, timezone, timedelta
from io import BytesIO

from telegram import Update
from telegram.ext import ContextTypes
from telegram.constants import ParseMode

logger = logging.getLogger(__name__)
BD_TZ = timezone(timedelta(hours=6))

_CANCEL = {}          # chat_id -> True
_RUNNING = {}         # chat_id -> asyncio.Task


def _owner_id() -> int:
    try:
        import bot as _bot
        return int(_bot.OWNER_ID or 0)
    except Exception:
        return int(os.getenv("OWNER_ID", "0") or 0)


def _log_error(msg: str):
    try:
        import bot as _bot
        _bot.log_error(msg)
    except Exception:
        logger.error(msg)


def request_cancel(chat_id: int) -> bool:
    if chat_id in _RUNNING:
        _CANCEL[chat_id] = True
        return True
    return False


def _bar(pct: int) -> str:
    filled = max(0, min(10, round(pct / 10)))
    return "█" * filled + "░" * (10 - filled)


def _fmt_secs(s) -> str:
    s = max(0, int(s))
    if s < 60:
        return f"{s}সে"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}মি {s}সে"
    h, m = divmod(m, 60)
    return f"{h}ঘ {m}মি"


def _fmt_clock(ts) -> str:
    return datetime.fromtimestamp(ts, BD_TZ).strftime("%I:%M:%S %p")


async def cmd_chorchatoken(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    uid = update.effective_user.id if update.effective_user else None
    # Delete first, whatever happens, so the token never sits in history.
    try:
        await msg.delete()
    except Exception:
        pass
    if uid != _owner_id():
        return
    parts = (msg.text or "").split(None, 1)
    token = parts[1].strip() if len(parts) > 1 else ""
    if "token=" in token:  # pasted cookie header / token=... form
        token = token.split("token=", 1)[1].split(";")[0].strip().strip('"').strip("'")
    if len(token) < 20 or any(c.isspace() for c in token):
        await context.bot.send_message(
            chat_id=msg.chat_id,
            text="ব্যবহার: <code>/chorchatoken &lt;token&gt;</code> — chorcha.net-এ login অবস্থায় cookie-র <code>token</code> value-টা দিন।",
            parse_mode=ParseMode.HTML)
        return
    try:
        from auto_storage import chorcha_token_set
        await chorcha_token_set(token)
    except Exception:
        _log_error("[/chorchatoken] token save failed")
        await context.bot.send_message(chat_id=msg.chat_id, text="❌ Token সেভ করা যায়নি। আবার চেষ্টা করুন।")
        return
    await context.bot.send_message(chat_id=msg.chat_id, text="✅ Chorcha token সেভ হয়েছে। এখন /auto নতুন session দিয়ে চলবে।")


async def cmd_auto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    uid = update.effective_user.id if update.effective_user else None
    if uid != _owner_id():
        await msg.reply_text("❌ এই কমান্ড শুধু Owner ব্যবহার করতে পারবেন।")
        return
    chat_id = msg.chat_id
    if chat_id in _RUNNING:
        await msg.reply_text("⏳ আগের /auto এখনো চলছে। শেষ হলে আবার দাও, অথবা /cancel দাও।")
        return
    _CANCEL.pop(chat_id, None)
    task = asyncio.create_task(_run_auto(update, context))
    _RUNNING[chat_id] = task
    try:
        await task
    finally:
        _RUNNING.pop(chat_id, None)
        _CANCEL.pop(chat_id, None)


async def _run_auto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from atlas_autoscrape import AutoScrapeError, run_auto_click_sequence
    msg = update.effective_message
    chat_id = msg.chat_id
    text = msg.text or ""
    lines = [l.rstrip() for l in text.split("\n")[1:] if l.strip() != ""]

    # Save-only: every line লেখা=link -> persist, no browser.
    if lines and all(
        "=" in l and not l.lower().startswith(("input:", "goto:"))
        and l.split("=", 1)[1].strip().startswith("http")
        for l in lines
    ):
        from auto_storage import auto_link_map_set
        saved, failed = [], []
        for l in lines:
            label, url = l.split("=", 1)
            label, url = unicodedata.normalize("NFC", label.strip()), url.strip()
            try:
                await auto_link_map_set(label, url)
                saved.append((label, url))
            except Exception as e:
                failed.append((label, str(e)))
        out = [f"✅ সেভ হয়েছে ({len(saved)}টা):"]
        out += [f"\"{lbl}\" → {url}" for lbl, url in saved]
        if failed:
            out.append(f"\n❌ সেভ ব্যর্থ ({len(failed)}টা):")
            out += [f"\"{lbl}\": {err}" for lbl, err in failed]
        out.append("\nপরে শুধু ওই লেখাগুলো লিখলেই bot এই লিংকগুলোতে যাবে।")
        await msg.reply_text("\n".join(out))
        return

    # Old>New shorthand expansion against first run.
    if lines:
        groups = [[]]
        for l in lines:
            if l.strip() in ("---", "***"):
                groups.append([])
            else:
                groups[-1].append(l)
        groups = [g for g in groups if g]
        if len(groups) > 1:
            base = groups[0]
            expanded = [base]
            for g in groups[1:]:
                if len(g) == 1 and ">" in g[0]:
                    old, new = g[0].split(">", 1)
                    old = old.strip()
                    new = re.sub(r"\(new\)\s*$", "", new.strip()).strip()
                    expanded.append([ln.replace(old, new) for ln in base])
                else:
                    expanded.append(g)
            lines = []
            for i, g in enumerate(expanded):
                if i > 0:
                    lines.append("---")
                lines.extend(g)

    if not lines:
        await msg.reply_text(
            "❌ Format:\n\n<code>/auto\nবাংলা\nপ্রথম পত্র\nঅধ্যায় ১\nটপিক ১</code>\n\n"
            "📌 প্রতি লাইনে একটা button/link-এর নাম, ক্রমানুসারে — bot click করে শেষ পেজের HTML থেকে MCQ extract করবে।\n\n"
            "📌 আলাদা আলাদা CSV চাইলে <code>---</code>/<code>***</code> দিয়ে ভাগ করো। "
            "শুধু নাম বদলাতে <code>OldName&gt;NewName</code>। "
            "Image-only card হলে <code>লেখা=লিংক</code> (সেভ হয়ে থাকবে)। "
            "নামে comma থাকলে double-quote দাও।",
            parse_mode=ParseMode.HTML)
        return

    # Token check: saved token or env (engine re-resolves the same way).
    from auto_storage import chorcha_token_get
    if not (await chorcha_token_get()) and not os.environ.get("CHORCHA_TOKEN", "").strip():
        await msg.reply_text("❌ Chorcha token সেট করা নেই — Owner /chorchatoken <token> দিয়ে সেভ করুন অথবা CHORCHA_TOKEN env সেট করুন।")
        return

    run_count = sum(1 for l in lines if l.strip() in ("---", "***")) + 1
    status = await msg.reply_text(
        f"🌐 <b>ATLAS AutoScrape</b>\n[{_bar(0)}] 0%\nশুরু হচ্ছে... ({run_count}টা run)",
        parse_mode=ParseMode.HTML)
    start_time = time.time()
    last_edit = {"t": 0.0}
    completed = []
    last_label = {"v": None}
    last_stage = {"v": None}

    def render(current_line, pct):
        elapsed = time.time() - start_time
        out = [f"🕐 শুরু হয়েছে: {_fmt_clock(start_time)}", f"⏱️ চলছে: {_fmt_secs(elapsed)}"]
        if pct and pct > 0:
            eta = (elapsed / pct) * (100 - pct)
            out.append(f"⏳ আনুমানিক বাকি: {_fmt_secs(eta)}")
            out.append(f"🏁 আনুমানিক শেষ হবে: {_fmt_clock(time.time() + eta)}")
        header = f"🌐 <b>ATLAS AutoScrape</b>\n[{_bar(pct)}] {pct}%\n" + "\n".join(out) + "\n"
        shown = completed[-15:]
        hidden = len(completed) - len(shown)
        body = f"…({hidden}টা আগের ধাপ সম্পন্ন)…\n" if hidden > 0 else ""
        if shown:
            body += "\n".join(shown) + "\n"
        return header + body + current_line

    async def edit_status(text_out):
        try:
            await status.edit_text(text_out, parse_mode=ParseMode.HTML)
        except Exception:
            pass

    async def progress(i, total, label):
        if _CANCEL.get(chat_id):
            raise AutoScrapeError("🛑 /cancel দিয়ে বন্ধ করা হয়েছে।")
        m = re.match(r"^\[run (\d+)/(\d+)\]\s*(.*)$", label)
        display, run_no, run_total = (m.group(3), m.group(1), m.group(2)) if m else (label, None, None)
        run_tag = f"রান {run_no}/{run_total} · " if run_no else ""
        stage_key = re.sub(r"[\d০-৯/]+.*$", "", label).strip()
        if (last_stage["v"] is not None and last_stage["v"] != stage_key
                and i > last_stage.get("i", 0)):
            completed.append(f"✅ {last_label['v']}")
        last_stage["i"] = max(last_stage.get("i", 0), i)
        last_stage["v"] = stage_key
        last_label["v"] = html_lib.escape(label)
        now_t = time.time()
        if now_t - last_edit["t"] < 0.6 and i != total:  # Telegram rate limit
            return
        last_edit["t"] = now_t
        pct = max(0, min(100, round((i / total) * 100))) if total else 0
        await edit_status(render(f"{run_tag}ধাপ {i}/{total}: \"{html_lib.escape(display)}\" (চলছে...)", pct))

    run_groups = [[]]
    for l in lines:
        if l.strip() in ("---", "***"):
            run_groups.append([])
        else:
            run_groups[-1].append(l)
    run_groups = [g for g in run_groups if any(x.strip() for x in g)]
    sent_any = {"v": False}

    async def on_run_complete(html_bytes, run_no, run_total):
        if _CANCEL.get(chat_id):
            raise AutoScrapeError("🛑 /cancel দিয়ে বন্ধ করা হয়েছে।")
        from atlas_mhtml import parse_mhtml_to_mcqs, results_to_csv_bytes
        topic = run_groups[run_no - 1][-1].strip() if run_no - 1 < len(run_groups) else f"run{run_no}"
        run_tag = f"রান {run_no}/{run_total} · " if run_total > 1 else ""

        async def final_update(text_out):
            if last_label["v"] is not None:
                completed.append(f"✅ {last_label['v']}")
                last_label["v"] = None
            await edit_status(render(f"{run_tag}{text_out}", 100))

        await final_update("📄 HTML থেকে MCQ বের করা হচ্ছে...")
        try:
            parsed = await asyncio.to_thread(parse_mhtml_to_mcqs, html_bytes, "auto-scrape.html")
            results = parsed["results"]
            skipped = parsed.get("skipped") or []
            total_seen = parsed.get("total_cards_seen")
            recheck = await asyncio.to_thread(parse_mhtml_to_mcqs, html_bytes, "auto-scrape.html")
            if len(recheck["results"]) > len(results):
                results, skipped = recheck["results"], recheck.get("skipped") or []
                total_seen = recheck.get("total_cards_seen")
            if skipped:
                reason_lines = "\n".join(f"  • কার্ড #{ci}: {r}" for ci, r in skipped[:10])
                more = f"\n  …আরও {len(skipped)-10}টা" if len(skipped) > 10 else ""
                _log_error(f"[/auto] run {run_no}: {len(skipped)} card skipped: {skipped}")
                await context.bot.send_message(chat_id=chat_id,
                    text=f"⚠️ রান {run_no}: {total_seen}টা কার্ডের মধ্যে {len(skipped)}টা MCQ হিসেবে বসেনি:\n{reason_lines}{more}")
        except Exception as e:
            _log_error(f"[/auto] HTML parse failed (run {run_no}): {e}")
            await context.bot.send_message(chat_id=chat_id, text=f"❌ রান {run_no}: MCQ extract ব্যর্থ হয়েছে: {e}")
            return

        if not results:
            await context.bot.send_message(chat_id=chat_id,
                text=f"❌ রান {run_no} ({topic}): কোনো MCQ খুঁজে পাওয়া যায়নি।")
            return

        await final_update(f"📊 CSV তৈরি হচ্ছে... ({len(results)}টা MCQ)")
        csv_bytes = await asyncio.to_thread(results_to_csv_bytes, results)
        safe_title = re.sub(r"[^\w\u0980-\u09FF\-]+", "_", topic)[:50] or f"ATLAS_AutoScrape_{run_no}"
        await final_update(f"📤 CSV পাঠানো হচ্ছে... ({len(results)}টা MCQ)")
        doc = BytesIO(csv_bytes)
        doc.name = f"ATLAS_{safe_title}.csv"
        await context.bot.send_document(
            chat_id=chat_id, document=doc,
            caption=(f"📚 {topic}\n📝 মোট MCQ: {len(results)}\n"
                     f"⏱️ সময় লেগেছে: {_fmt_secs(time.time() - start_time)}\n"
                     f"🕐 শুরু: {_fmt_clock(start_time)} → 🏁 শেষ: {_fmt_clock(time.time())}\n"
                     f"🚀 ATLAS APP (HTML-parse, no AI-vision)"
                     + (f"\n({run_no}/{run_total})" if run_total > 1 else "")))
        sent_any["v"] = True

    async def on_run_error(err_text, run_no, run_total):
        _log_error(f"[/auto] {err_text}")
        await context.bot.send_message(
            chat_id=chat_id, text=f"❌ {err_text}\n⏭️ বাকি run চলতে থাকবে...")

    overall_timeout_s = 2700 * run_count
    try:
        await asyncio.wait_for(
            run_auto_click_sequence(lines, progress_cb=progress, on_run_complete=on_run_complete, on_run_error=on_run_error),
            timeout=overall_timeout_s)
    except asyncio.TimeoutError:
        _log_error(f"[/auto] timed out after {overall_timeout_s}s ({run_count} run)")
        await context.bot.send_message(chat_id=chat_id,
            text=f"❌ {overall_timeout_s}s পার হয়ে গেছে, কাজ আটকে গিয়েছিল — বন্ধ করে দেওয়া হলো। হয়ে যাওয়া CSV উপরে থাকতে পারে। আবার চেষ্টা করো।")
        return
    except AutoScrapeError as e:
        _log_error(f"[/auto] {e}")
        await context.bot.send_message(chat_id=chat_id, text=str(e) if str(e).startswith("🛑") else f"❌ {e}")
        return
    except Exception as e:
        _log_error(f"[/auto] navigation failed: {e}")
        await context.bot.send_message(chat_id=chat_id, text=f"❌ Navigation ব্যর্থ হয়েছে: {e}")
        return
    finally:
        try:
            await status.delete()
        except Exception:
            pass

    if not sent_any["v"]:
        await context.bot.send_message(chat_id=chat_id, text="❌ কোনো run থেকেই MCQ পাওয়া যায়নি।")
