# ============================================================
# ATLAS BOT — Poll Copy (poll_copy.py)
# DM te just 2 ta t.me link dile (admin/permitted user):
# Telethon দিয়ে source channel/group (thread/topic সহ) থেকে
# first_link → second_link range এর সব quiz poll extract করে।
#   - Admin       → CSV file + "📊 Poll Practice" button (tap
#                    korle direct poll ashe, kono extra text na)
#   - Permitted   → shorashori poll pathay, kono CSV/button/
#                    extra step chara
# Real correct answer bot নিজে vote দিয়ে Telegram থেকে confirm
# করে বের করে (guaranteed, retry সহ)।
#
# Extraction logic (parse_tg_link, extract_polls_telethon,
# rate limiter, CSV builder) QuizBot repo-র poll_extract.py
# থেকে reused — same SESSION_STRING/API_ID/API_HASH ব্যবহার করে,
# কারণ userbot session ইতিমধ্যে সেখানে সেট করা আছে ও bot+account
# দুটোই ওই channel/group-এ admin।
# ============================================================

import os
import re
import csv
import asyncio
import logging
import time
from io import StringIO, BytesIO

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger("atlas.poll_copy")



API_ID      = int(os.environ.get("API_ID", "33312774"))
API_HASH    = os.environ.get("API_HASH", "883db3366f8759d1d14c861c0d628232")
SESSION_STR = os.environ.get("SESSION_STRING", "")
print(f"[pollcopy] SESSION_STRING loaded: len={len(SESSION_STR)}", flush=True)
_PROCESS_START_TIME = time.time()




# ── Link parser (identical contract to QuizBot's poll_extract.py) ──
def parse_tg_link(link: str):
    """
    Returns (channel_entity, msg_id, topic_id)
    Private:       t.me/c/123/456       → (int(-100123), 456, None)
    Private topic: t.me/c/123/3/456     → (int(-100123), 456, 3)
    Public:        t.me/mychan/456       → ("mychan", 456, None)
    Public topic:  t.me/mychan/3/456    → ("mychan", 456, 3)
    """
    link = link.strip().rstrip("/")
    m = re.search(r"t\.me/c/(\d+)/(\d+)/(\d+)", link)
    if m:
        return int(f"-100{m.group(1)}"), int(m.group(3)), int(m.group(2))
    m = re.search(r"t\.me/c/(\d+)/(\d+)", link)
    if m:
        return int(f"-100{m.group(1)}"), int(m.group(2)), None
    m = re.search(r"t\.me/([A-Za-z0-9_]+)/(\d+)/(\d+)", link)
    if m:
        return m.group(1), int(m.group(3)), int(m.group(2))
    m = re.search(r"t\.me/([A-Za-z0-9_]+)/(\d+)", link)
    if m:
        return m.group(1), int(m.group(2)), None
    return None, None, None


class _AdaptiveRateLimiter:
    """Same proactive+reactive limiter as QuizBot's poll_extract.py --
    keeps Telethon SendVoteRequest calls under Telegram's real limits
    instead of hitting FloodWait reactively."""
    def __init__(self):
        self.current_delay = 0.8
        self.flood_hits = 0
        self.max_per_minute = 20
        self.request_times = []

    def register_flood_wait(self, wait_seconds: float):
        self.flood_hits += 1
        self.current_delay = min(self.current_delay * 2.5, 15.0)
        self.max_per_minute = max(5, int(self.max_per_minute * 0.5))
        logger.warning(f"[poll_copy] FloodWait #{self.flood_hits} ({wait_seconds}s) — delay {self.current_delay:.1f}s")

    async def wait_before_request(self):
        now = time.monotonic()
        self.request_times = [t for t in self.request_times if now - t < 60]
        if len(self.request_times) >= self.max_per_minute:
            oldest = self.request_times[0]
            wait_needed = 60 - (now - oldest) + 0.5
            if wait_needed > 0:
                await asyncio.sleep(wait_needed)
        await asyncio.sleep(self.current_delay)
        self.request_times.append(time.monotonic())


_rate_limiter = _AdaptiveRateLimiter()


def _extract_poll_results_from_updates(vote_res):
    """SendVoteRequest returns an Updates object, not a Poll directly --
    the actual results live inside vote_res.updates as an UpdateMessagePoll."""
    try:
        for upd in getattr(vote_res, "updates", []):
            if hasattr(upd, "results") and hasattr(upd, "poll_id"):
                return upd.results
    except Exception:
        pass
    return None


async def _process_single_poll(client, channel, message):
    """Vote on the poll (guaranteed, infinite retry unless the message/poll
    itself is gone) so Telegram reveals which option is correct + any
    solution/explanation text, then return the MCQ as a plain dict."""
    from telethon.tl import functions
    from telethon.errors import FloodWaitError

    p = message.poll.poll
    q_text = p.question.text if hasattr(p.question, "text") else str(p.question)

    options = []
    for ans in p.answers:
        opt = ans.text.text if hasattr(ans.text, "text") else str(ans.text)
        options.append(opt)

    def _parse_results(res):
        cidx, expl = 0, ""
        found = False
        if res and getattr(res, "results", None):
            for i, r in enumerate(res.results):
                if getattr(r, "correct", False):
                    cidx = i
                    found = True
                    break
        if res and getattr(res, "solution", None):
            expl = res.solution
        return cidx, expl, found

    correct_idx, explanation, found = 0, "", False
    try:
        correct_idx, explanation, found = _parse_results(message.poll.results)
    except Exception:
        pass

    max_wait = 6.0
    attempt = 0
    while not found:
        attempt += 1
        await _rate_limiter.wait_before_request()
        try:
            vote_res = await client(functions.messages.SendVoteRequest(
                peer=channel, msg_id=message.id, options=[p.answers[0].option]
            ))
            vote_poll_results = _extract_poll_results_from_updates(vote_res)
            if vote_poll_results:
                correct_idx, explanation, found = _parse_results(vote_poll_results)
        except FloodWaitError as fw:
            logger.warning(f"[poll_copy] msg {message.id}: FloodWait {fw.seconds}s")
            _rate_limiter.register_flood_wait(fw.seconds)
            await asyncio.sleep(fw.seconds + 1)
        except Exception:
            pass  # already voted -- fine, fall through to refetch

        if found:
            break

        wait = min(1.0 + attempt * 0.5, max_wait)
        await asyncio.sleep(wait)
        await _rate_limiter.wait_before_request()
        try:
            fetched = await client.get_messages(channel, ids=message.id)
            if not fetched or not fetched.poll:
                logger.warning(f"[poll_copy] msg {message.id}: message/poll gone — best-effort fallback")
                break
            correct_idx, explanation, found = _parse_results(fetched.poll.results)
        except Exception:
            pass

        if found:
            break

        if attempt % 5 == 0:
            await _rate_limiter.wait_before_request()
            try:
                fresh_entity = await client.get_entity(channel)
                fetched = await client.get_messages(fresh_entity, ids=message.id)
                if fetched and fetched.poll:
                    correct_idx, explanation, found = _parse_results(fetched.poll.results)
            except Exception:
                pass

    if len(options) > 4:
        if found and correct_idx >= 4:
            options = options[:3] + [options[correct_idx]]
            correct_idx = 3
        else:
            options = options[:4]

    return {
        "question": q_text[:290],  # Telegram poll question hard cap is 300 chars
        "options": [o[:100] for o in options],  # option hard cap is 100 chars
        "correct_idx": correct_idx,
        "answer": correct_idx + 1,  # 1-based, matches QuizBot's CSV "answer" column
        "explanation": (explanation or "")[:195],  # explanation hard cap is 200 chars
    }, found


def build_csv(polls: list) -> bytes:
    """Same shape as QuizBot's poll_extract.py build_csv --
    Columns: questions,option1..option5,answer,explanation,type,section
    utf-8-sig so Bengali text opens correctly in Excel."""
    output = StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)
    writer.writerow([
        "questions",
        "option1", "option2", "option3", "option4", "option5",
        "answer", "explanation", "type", "section"
    ])
    for p in polls:
        padded = (p["options"] + ["", "", "", "", ""])[:5]
        writer.writerow([
            p["question"],
            padded[0], padded[1], padded[2], padded[3], padded[4],
            p["answer"],
            p["explanation"],
            1,
            1,
        ])
    return output.getvalue().encode("utf-8-sig")


async def extract_polls_telethon(channel, start_id: int, end_id: int, topic_id=None, progress_cb=None) -> list:
    """Scans start_id..end_id and returns a list of extracted MCQ dicts, in
    original order. When topic_id is given, uses Telegram's own server-side
    reply_to=topic_id filter (same reliable approach as QuizBot's
    poll_extract.py) instead of guessing at raw reply_to attribute shapes."""
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from telethon.errors import FloodWaitError

    polls = []
    client = TelegramClient(StringSession(SESSION_STR), API_ID, API_HASH)
    try:
        await asyncio.wait_for(client.connect(), timeout=15)
    except asyncio.TimeoutError:
        raise RuntimeError("Telethon client.connect() 15s এ timeout — Render network/Telegram DC issue")
    if not await client.is_user_authorized():
        raise RuntimeError("SESSION_STRING invalid/expired — is_user_authorized()=False। নতুন session string বানাও।")
    try:
        entity = await client.get_entity(channel)
        checked = 0
        found_count = 0
        t0 = time.monotonic()

        quiz_messages = []
        if topic_id is not None:
            # Server-side topic filter -- Telegram only returns messages
            # actually in this forum topic, no manual attribute matching.
            attempts = 0
            while True:
                try:
                    async for message in client.iter_messages(
                        entity, reply_to=topic_id, min_id=start_id - 1, max_id=end_id + 1, reverse=True
                    ):
                        checked += 1
                        if message.poll and getattr(message.poll.poll, "quiz", False):
                            quiz_messages.append(message)
                        if progress_cb:
                            await progress_cb(checked, len(quiz_messages), time.monotonic() - t0)
                    break
                except FloodWaitError as fw:
                    _rate_limiter.register_flood_wait(fw.seconds)
                    await asyncio.sleep(fw.seconds + 1)
                except Exception as e:
                    attempts += 1
                    logger.warning(f"[poll_copy] topic-scan error (attempt {attempts}): {e}")
                    if attempts >= 5:
                        raise
                    await asyncio.sleep(2.0 * attempts)
        else:
            ids = list(range(start_id, end_id + 1))
            BATCH = 100
            for i in range(0, len(ids), BATCH):
                batch_ids = ids[i:i + BATCH]
                messages = await client.get_messages(entity, ids=batch_ids)
                for message in messages:
                    checked += 1
                    if message and getattr(message, "poll", None) and getattr(message.poll.poll, "quiz", False):
                        quiz_messages.append(message)
                if progress_cb:
                    await progress_cb(checked, len(quiz_messages), time.monotonic() - t0)

        for message in quiz_messages:
            mcq, ok = await _process_single_poll(client, entity, message)
            if mcq["question"]:
                polls.append(mcq)
                found_count += 1
            await asyncio.sleep(_rate_limiter.current_delay)
    finally:
        await client.disconnect()
    return polls


# In-memory cache: pcpoll_<id> -> list of mcq dicts, so the admin's "📊 Poll
# Practice" button can send polls without re-extracting/re-voting. Cleared
# entries older than 1h are dropped lazily on each new insert to avoid
# unbounded growth if a button never gets clicked.
_pcpoll_cache: dict = {}
_PCPOLL_CACHE_TTL = 3600


def _pcpoll_cache_put(mcqs: list) -> str:
    now = time.monotonic()
    # lazy cleanup
    for k in [k for k, (_, ts) in _pcpoll_cache.items() if now - ts > _PCPOLL_CACHE_TTL]:
        _pcpoll_cache.pop(k, None)
    import uuid as _uuid
    key = _uuid.uuid4().hex[:12]
    _pcpoll_cache[key] = (mcqs, now)
    return key


import re as _re_html
def _strip_html_text(s) -> str:
    """Poll question/option/explanation plain text: stored <b> etc tag
    literal dekhabe na — tag khule, entity decode kore dao."""
    s = str(s or "")
    s = _re_html.sub(r"<br\s*/?>", "\n", s, flags=_re_html.I)
    s = _re_html.sub(r"<[^>]+>", "", s)
    return (s.replace("&lt;", "<").replace("&gt;", ">")
             .replace("&quot;", '"').replace("&#39;", "'")
             .replace("&nbsp;", " ").replace("&amp;", "&"))


async def _send_polls_direct(chat_id: int, context, mcqs: list, back_link: str = None) -> int:
    """Sends each mcq as a fresh live quiz poll, no pre-message, no
    countdown, no extra text -- just the polls, one after another.
    If back_link is given, a single inline button is attached to the
    LAST poll only, so it doesn't clutter every message."""
    from telegram import Poll, InlineKeyboardMarkup, InlineKeyboardButton
    from telegram.error import TelegramError, RetryAfter
    sent = 0
    failed = 0
    for idx, mcq in enumerate(mcqs):
        options = mcq["options"]
        correct_id = mcq["correct_idx"]
        if correct_id >= len(options) or correct_id < 0:
            correct_id = 0
        opts = options if len(options) >= 2 else options + ["N/A"]
        # Telegram hard limits: question <=300 chars, each option <=100 chars,
        # explanation <=200 chars. Violating these makes send_poll raise
        # BadRequest, which was previously only logged and silently dropped
        # the poll with no trace to the user. Truncate defensively instead.
        question = _strip_html_text(mcq["question"] or "প্রশ্ন")[:300]
        opts = [_strip_html_text(o)[:100] for o in opts][:10]
        explanation = _strip_html_text(mcq["explanation"]) or None
        if explanation:
            explanation = explanation[:200]
        is_last = (idx == len(mcqs) - 1)
        try:
            await context.bot.send_poll(
                chat_id=chat_id,
                question=question,
                options=opts,
                type=Poll.QUIZ,
                correct_option_id=correct_id,
                explanation=explanation,
                is_anonymous=True,
            )
            sent += 1
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                await context.bot.send_poll(
                    chat_id=chat_id, question=question,
                    options=opts, type=Poll.QUIZ, correct_option_id=correct_id,
                    explanation=explanation, is_anonymous=True,
                )
                sent += 1
            except Exception as e2:
                failed += 1
                logger.error(f"[pollcopy] retry-after send failed: {e2}")
        except TelegramError as e:
            failed += 1
            logger.error(f"[pollcopy] send_poll failed (q='{question[:50]}...'): {e}")
        await asyncio.sleep(0.6)
    if failed:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"⚠️ {sent}টি poll পাঠানো হয়েছে, {failed}টি পাঠাতে ব্যর্থ হয়েছে।"
            )
        except Exception:
            pass
    if back_link:
        try:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("পোলের গ্রুপে ফিরতে ক্লিক করুন", url=back_link)]])
            await context.bot.send_message(chat_id=chat_id, text="\u2063", reply_markup=kb)
        except Exception as e:
            logger.warning(f"[pollcopy] back-link button failed: {e}")
    return sent


async def handle_pcpoll_button(query, cache_key: str, context):
    """Admin tapped the '📊 Poll Practice' button under the CSV -- send the
    already-extracted polls directly into this chat. No extra text before
    them; a single line after confirms completion."""
    entry = _pcpoll_cache.get(cache_key)
    if not entry:
        await query.message.reply_text("❌ এই poll set আর available নেই (মেয়াদ শেষ)। আবার link পাঠাও।")
        return
    mcqs, _ = entry
    chat_id = query.message.chat_id
    await _send_polls_direct(chat_id, context, mcqs)


async def run_poll_copy(update, context, links: list, mode: str):
    """Core extraction logic shared by both paths. mode='csv' (admin: CSV
    file + 'Poll Practice' button) or mode='poll' (permitted user: polls
    sent directly, no CSV, no extra messages/steps).
    links must be exactly 2 t.me URLs (order doesn't matter, smaller msg_id
    is treated as range start automatically)."""
    try:
        await _run_poll_copy_inner(update, context, links, mode)
    except Exception as e:
        import traceback
        tb = traceback.format_exc()
        logger.error(f"[pollcopy] unhandled error: {type(e).__name__}: {e}\n{tb}")
        try:
            await update.message.reply_text(
                f"⚠️ Unexpected error: {type(e).__name__}\n"
                f"📝 {str(e)[:400]}\n\n"
                f"```\n{tb[-800:]}\n```"
            )
        except Exception:
            await update.message.reply_text(
                f"⚠️ Unexpected error: {type(e).__name__}: {str(e)[:300]}"
            )


async def _run_poll_copy_inner(update, context, links: list, mode: str):
    ch1, start_id, topic1 = parse_tg_link(links[0])
    ch2, end_id, topic2 = parse_tg_link(links[1])

    if not ch1 or not start_id or not end_id:
        await update.message.reply_text("❌ Link parse হয়নি। সঠিক Telegram link দাও।\n🔁 আবার সঠিক link দুটো পাঠিয়ে চেষ্টা করো।")
        return
    if ch1 != ch2:
        await update.message.reply_text("❌ দুটো link একই channel/group এর হতে হবে!\n🔁 আবার link দুটো ঠিক করে পাঠাও।")
        return

    topic_id = topic1 or topic2
    if start_id > end_id:
        start_id, end_id = end_id, start_id

    total = end_id - start_id + 1

    if not SESSION_STR:
        import time as _t
        import socket
        _boot_age = _t.time() - _PROCESS_START_TIME
        _session_like = [k for k in os.environ.keys() if "SESSION" in k.upper()]
        _hostname = socket.gethostname()
        _pid = os.getpid()
        _all_keys = sorted(os.environ.keys())
        await update.message.reply_text(
            f"⚠️ SESSION_STRING env var সেট নেই বা খালি (len={len(SESSION_STR)})।\n"
            f"🕐 এই process {_boot_age:.0f}s আগে শুরু হয়েছে।\n"
            f"🖥️ Host: {_hostname} | PID: {_pid}\n"
            f"🔍 'SESSION' word থাকা env var keys: {_session_like if _session_like else 'কোনোটাই নাই'}\n"
            f"📋 মোট env var সংখ্যা: {len(_all_keys)}\n"
            f"📋 সব keys: {', '.join(_all_keys)}"
        )
        return

    def _progress_bar(pct: int, width: int = 10) -> str:
        filled = round(width * pct / 100)
        return "▓" * filled + "░" * (width - filled)

    if mode == "csv":
        status = await update.message.reply_text(f"🔍 স্ক্যান শুরু হচ্ছে...\n{start_id} → {end_id} · {total} messages")

        async def progress(checked, found, elapsed):
            try:
                pct = int(checked / total * 100) if total else 0
                await status.edit_text(
                    f"🔍 স্ক্যান করা হচ্ছে\n"
                    f"{_progress_bar(pct)}  {pct}%\n"
                    f"চেক হয়েছে: {checked}/{total}  ·  Poll পাওয়া গেছে: {found}"
                )
            except Exception:
                pass
    else:
        # Permitted user (poll mode): also show progress so they know
        # the bot is working, just without the CSV/button step after.
        status = await update.message.reply_text(f"🔍 স্ক্যান শুরু হচ্ছে...\n{start_id} → {end_id} · {total} messages")

        async def progress(checked, found, elapsed):
            try:
                pct = int(checked / total * 100) if total else 0
                await status.edit_text(
                    f"🔍 স্ক্যান করা হচ্ছে\n"
                    f"{_progress_bar(pct)}  {pct}%\n"
                    f"চেক হয়েছে: {checked}/{total}  ·  Poll পাওয়া গেছে: {found}"
                )
            except Exception:
                pass

    try:
        mcqs = await extract_polls_telethon(ch1, start_id, end_id, topic_id=topic_id, progress_cb=progress)
    except Exception as e:
        import traceback
        err_type = type(e).__name__
        logger.error(f"[pollcopy] Telethon error: {err_type}: {e}\n{traceback.format_exc()}")
        await status.edit_text(
            f"⚠️ Error: {err_type}\n"
            f"📝 {str(e)[:300]}\n"
            f"🔁 আবার link দুটো পাঠিয়ে চেষ্টা করো।"
        )
        return

    if not mcqs:
        msg = f"{_progress_bar(100)}  100%\n😕 কোনো quiz poll পাওয়া যায়নি।\n({total} messages চেক হয়েছে)\n🔁 সঠিক range দিয়ে আবার link পাঠাও।"
        await status.edit_text(msg)
        return

    if mode == "poll":
        # Permitted user: show final scan result, then send polls.
        try:
            await status.edit_text(
                f"{_progress_bar(100)}  100%\n"
                f"✅ {len(mcqs)}টি poll পাওয়া গেছে — পাঠানো হচ্ছে..."
            )
            await _send_polls_direct(update.effective_chat.id, context, mcqs, back_link=links[1])
        except Exception as e:
            logger.error(f"[pollcopy] _send_polls_direct crashed: {e}")
            await update.message.reply_text(f"⚠️ Poll পাঠাতে সমস্যা হয়েছে।\n🔁 আবার link দুটো পাঠিয়ে চেষ্টা করো।")
        return

    # Admin: CSV + inline "Poll Practice" button.
    await status.edit_text(
        f"{_progress_bar(100)}  100%\n"
        f"✅ {len(mcqs)}টি poll পাওয়া গেছে — CSV তৈরি হচ্ছে..."
    )
    csv_bytes = build_csv(mcqs)
    filename = f"polls_{start_id}_{end_id}.csv"
    cache_key = _pcpoll_cache_put(mcqs)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("📊 Poll Practice", callback_data=f"pcpoll_{cache_key}")]])
    await update.message.reply_document(
        document=BytesIO(csv_bytes),
        filename=filename,
        caption=f"✅ {len(mcqs)}টি poll extract হয়েছে (CSV)।",
        reply_markup=kb,
    )


async def handle_dm_poll_links(update: "Update", context: "ContextTypes.DEFAULT_TYPE") -> bool:
    """DM-only: if an admin OR permitted user sends exactly 2 t.me links (no
    command, any order, newline/space separated) it's treated as a
    poll-copy request.
    - Admin  -> CSV file + a '📊 Poll Practice' inline button (tap to send
      the polls directly, no extra text).
    - Permitted user (non-admin) -> polls are sent directly right away, no
      CSV, no button, no extra questions/steps.
    Returns True if handled (so the caller can stop the handler chain),
    False otherwise so normal text flows continue untouched."""
    if update.effective_chat.type != "private":
        return False
    from bot import is_admin, is_permitted, get_user_info
    user = get_user_info(update)
    try:
        admin = is_admin(user['user_id'])
    except Exception as e:
        logger.error(f"[pollcopy] is_admin check failed for {user['user_id']}: {e}")
        admin = False
    try:
        permitted = is_permitted(user['user_id'])
    except Exception as e:
        logger.error(f"[pollcopy] is_permitted check failed for {user['user_id']}: {e}")
        permitted = False
    logger.info(f"[pollcopy] DM link-check uid={user['user_id']} admin={admin} permitted={permitted}")
    if not (admin or permitted):
        return False
    text = (update.message.text or "").strip()
    if not text or text.startswith("/"):
        return False
    links = [l.strip() for l in re.split(r'[\s\n]+', text) if "t.me/" in l]
    if len(links) != 2:
        return False
    mode = "csv" if admin else "poll"
    await run_poll_copy(update, context, links, mode=mode)
    return True


async def handle_pollcopy_command(update, context):
    """
    /pollcopy
    https://t.me/c/.../101
    https://t.me/c/.../250

    Extracts every quiz poll in that range (topic-filtered if a topic link
    is given) and sends back a CSV file (QuizBot-style) — no live poll
    reposting. Kept as a fallback entry point alongside the DM-2-links
    shortcut.
    """
    from bot import is_admin, is_permitted, get_user_info  # local import avoids circular import at module load

    user = get_user_info(update)
    admin = is_admin(user['user_id'])
    permitted = is_permitted(user['user_id'])
    if not (admin or permitted):
        await update.message.reply_text("❌ এই কমান্ড শুধু admin/permitted user ব্যবহার করতে পারবে।")
        return

    text = update.message.text or ""
    body = re.sub(r"^/pollcopy\s*", "", text, flags=re.IGNORECASE).strip()
    lines = [l.strip() for l in body.splitlines() if l.strip()]
    links = [l for l in lines if "t.me/" in l]

    if len(links) < 2:
        await update.message.reply_text(
            "❌ দুটো link দাও!\n\n"
            "📌 Format:\n"
            "/pollcopy\n"
            "https://t.me/c/.../101\n"
            "https://t.me/c/.../250"
        )
        return

    mode = "csv" if admin else "poll"
    await run_poll_copy(update, context, links[:2], mode=mode)
