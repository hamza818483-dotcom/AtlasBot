# ============================================================
# ATLAS MCQ BOT - Complete Telegram Bot
# ============================================================

# ============================================================
# SECTION 1: IMPORTS
# ============================================================
import asyncio
import json
import time
import traceback
import random
import uuid
import os
import base64
import hashlib
import re
import difflib
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import csv
from typing import Optional, Dict, List, Tuple, Any


# Telegram Bot
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton,
    Poll, BotCommand, BotCommandScopeDefault, MenuButtonDefault
)
from telegram.ext import (
    Application, ApplicationBuilder,
    CommandHandler, MessageHandler, CallbackQueryHandler,
    PollAnswerHandler, filters, ContextTypes, ApplicationHandlerStop
)
from telegram.request import HTTPXRequest
from telegram.constants import ParseMode
from telegram.error import TelegramError, RetryAfter, Forbidden, BadRequest
from telegram.helpers import escape_markdown

# Supabase
from supabase import create_client, Client

# ATLAS Dual Storage (D1 primary + Supabase overflow)
from storage import (
    dual_insert, dual_get_mcq, enforce_quotas,
    bind_supabase, bootstrap_d1_schema, d1_enabled
)

# Image Processing
from PIL import Image, ImageDraw, ImageFont

# HTTP
import httpx
import aiohttp

# ============================================================
# SECTION 2: CONFIGURATION
# ============================================================

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
AI_OFF_MSG = "⏸️ MCQ তৈরি এখন সাময়িকভাবে বন্ধ আছে। নতুন সিস্টেম চালু হলে আবার চেষ্টা করুন।"

import queue_state  # in-memory pending count for the 5s pickup poll (no DB)
import page_fp  # near-duplicate page fingerprint for MCQ cache

# Muse queue system: image + type button -> queue row -> Muse makes MCQs.
QUEUE_GROUP_ID = -1005837164302  # "Request Update" group
QUEUE_TOPIC_ID = 27  # "User Requests" topic, Request Update group (verified live 2026-12-18)

SUPABASE_URL = "https://wbdyjpjbczfunyhhmtry.supabase.co"
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY") or os.getenv("SUPABASE_ANON_KEY") or "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6IndiZHlqcGpiY3pmdW55aGhtdHJ5Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODA2OTI5ODAsImV4cCI6MjA5NjI2ODk4MH0.0WR1sgVsl_1XWZfSd0Pwoe6Uxp-2GMTksfseMn5aWjg"  # env service key thakle setai, na hole anon fallback (2027-01-01 busy fix)
SUPABASE_BACKUP_URL = os.getenv("SUPABASE_BACKUP_URL", "").rstrip("/")
SUPABASE_BACKUP_KEY = os.getenv("SUPABASE_BACKUP_KEY", "")

# Single deployment: Render only (atlasbot-q4f4).
# Telegram API is reached directly, no proxy.
RENDER_URL = os.getenv("RENDER_URL", "https://atlasbot-q4f4.onrender.com").rstrip("/")
PUBLIC_BASE_URL = RENDER_URL

DEFAULT_TIMER = 30
DEFAULT_FREE_LIMIT = 3
DEFAULT_DAILY_LIMIT = 5
DEFAULT_NEGATIVE_MARK = -0.50
NEW_PRACTICE_COUNT = 15
MAX_MCQ = 200   # effectively no cap: as many as the page info allows
MIN_MCQ = 3
POLL_DELAY = 1.5

FREE_NEW_EXAM_LIMIT = 2
PERMITTED_NEW_EXAM_LIMIT = 20

BOT_USERNAME = ""  # filled at startup for deep links

BUSY_MSG = "🤖 এটলাস বট এই মুহূর্তে ব্যস্ত আছে!\nকিছুক্ষণ অপেক্ষা করে আবার চেষ্টা করুন। 🙏\n\nবারবার সমস্যা হলে Owner কে জানান।\n🔗 Owner: @rafi_somc"

try:
    BD_TZ = timezone(timedelta(hours=6))
except:
    BD_TZ = datetime.now().astimezone().tzinfo

LOG_DIR = "logs"
os.makedirs(LOG_DIR, exist_ok=True)

PROCESSING_MSG = """
🔄 {first_name}, আপনার MCQ তৈরি করা হচ্ছে...
📊 Today: {attempt}/{limit}
⏱️ আনুমানিক সময়: {eta} সেকেন্ড
🕐 শেষ হবে: {end_time}
"""

PREMIUM_MSG = """
🌟 প্রিমিয়াম ফিচার!
আপনার আজকের ফ্রি লিমিট শেষ হয়ে গেছে।
আগামীকাল আবার চেষ্টা করুন অথবা এডমিনের সাথে যোগাযোগ করুন।
"""

# ============================================================
# SECTION 3: SUPABASE CLIENT SETUP (+ v4.0 backup mirror)
# ============================================================
supabase: Client = None
supabase_backup: Client = None

import threading as _threading
_SB_LOCK = _threading.RLock()


def get_supabase() -> Client:
    global supabase
    if supabase is not None:
        return supabase
    with _SB_LOCK:
      if supabase is None:
        try:
            supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
            # postgrest এর httpx session এ keepalive disable করো
            # idle connection server side বন্ধ হলে RemoteProtocolError আসে
            try:
                new_session = httpx.Client(
                    http2=False,
                    timeout=8,
                    limits=httpx.Limits(
                        max_keepalive_connections=0,
                        max_connections=14,
                        keepalive_expiry=0,
                    ),
                )
                # Copy existing headers/auth to new session
                new_session.headers.update(supabase.postgrest.session.headers)
                supabase.postgrest.session = new_session
                log("✅ Supabase client initialized (keepalive disabled)")
            except Exception as patch_err:
                log(f"⚠️ Session patch failed (non-critical): {patch_err}")
        except Exception as e:
            log_error(f"Supabase init failed: {e}")
            raise
    return supabase

def _reset_supabase_client() -> None:
    """force-recreate the Supabase client with HTTP/1.1 patch."""
    global supabase
    supabase = None
    log("🔄 Supabase client reset — will recreate with HTTP/1.1 on next call")

def supabase_call(fn, *, retries: int = 1):
    """v4.1: run a Supabase operation with one automatic retry on
    transient connection errors (ConnectionTerminated, RemoteProtocolError,
    ConnectError). `fn` takes the client and returns the result of .execute().
    Use for any new/critical Supabase call sites; existing call sites are
    unaffected and keep working as before."""
    last_exc = None
    for attempt in range(retries + 1):
        try:
            return fn(get_supabase())
        except (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError) as e:
            last_exc = e
            _reset_supabase_client()
            if attempt < retries:
                continue
            raise
    if last_exc:
        raise last_exc

def _patch_supabase_execute_with_retry() -> None:
    """v4.2: monkey-patch postgrest's execute() so EVERY existing
    get_supabase().table(...).execute() call (36+ call sites across this
    file) auto-retries once on transient HTTP/2 ConnectionTerminated
    errors, without needing to touch any of those call sites individually."""
    try:
        from postgrest._sync.request_builder import SyncQueryRequestBuilder
    except ImportError:
        log_error("Could not patch postgrest execute() — retry-on-disconnect disabled")
        return

    original_execute = SyncQueryRequestBuilder.execute

    def _is_transient(e):
        if isinstance(e, (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadError, httpx.TimeoutException)):
            return True
        msg = str(e)
        if "JSON could not be generated" in msg or any(c in msg for c in ("522", "523", "524", "502", "503", "Connection timed out")):
            return True
        return False

    def patched_execute(self):
        last_exc = None
        for attempt in range(2):  # initial try + 1 retry (loop-block guard)
            try:
                return original_execute(self)
            except Exception as e:
                if not _is_transient(e):
                    raise
                last_exc = e
                _reset_supabase_client()
                get_supabase()
                if attempt < 1:
                    time.sleep(0.4)
        log(f"[Supabase] All attempts failed: {type(last_exc).__name__}: {last_exc}", "WARNING")
        raise last_exc

    SyncQueryRequestBuilder.execute = patched_execute

_patch_supabase_execute_with_retry()

# ── Scale: run blocking Supabase helpers in a dedicated thread pool so one
# slow DB call never freezes the event loop for every other user. ──
from concurrent.futures import ThreadPoolExecutor as _TPE
_DB_POOL = _TPE(max_workers=int(os.getenv("DB_THREADS", "12")), thread_name_prefix="db")


async def _db(fn, *args, **kwargs):
    """Await a blocking (sync) helper without blocking the event loop."""
    loop = asyncio.get_running_loop()
    if kwargs:
        import functools as _ft
        return await loop.run_in_executor(_DB_POOL, _ft.partial(fn, *args, **kwargs))
    return await loop.run_in_executor(_DB_POOL, fn, *args)


def get_supabase_backup() -> Optional[Client]:
    """v4.0: optional secondary Supabase mirror. Silent if not configured."""
    global supabase_backup
    if not SUPABASE_BACKUP_URL or not SUPABASE_BACKUP_KEY:
        return None
    if supabase_backup is None:
        try:
            supabase_backup = create_client(SUPABASE_BACKUP_URL, SUPABASE_BACKUP_KEY)
            log("✅ Supabase BACKUP client initialized")
        except Exception as e:
            log_error(f"Supabase backup init failed: {e}")
            return None
    return supabase_backup

def mirror_insert(table: str, row: Dict) -> None:
    """v4.0: fire-and-forget mirror to backup DB. Never raises, never blocks logic."""
    try:
        bk = get_supabase_backup()
        if bk:
            bk.table(table).insert(row).execute()
    except Exception:
        pass

def init_database():
    try:
        client = get_supabase()
        log("✅ Supabase database ready (tables managed via Dashboard)")
    except Exception as e:
        log_error(f"Database init error: {e}")

# ============================================================
# SECTION 4: IMAGE HELPERS (generation service removed)
# ============================================================

def _ingest_shrink(image_bytes: bytes, max_dim: int = 1200, quality: int = 80) -> bytes:
    """RAM guard: shrink oversized uploads (phone photos / image documents)
    ONCE at ingest so every later PIL step works on a small image.
    Uses draft() for JPEG so the full-size bitmap is never decoded. Falls back
    to the original bytes on any error."""
    try:
        if len(image_bytes) < 350_000:
            return image_bytes
        im = Image.open(BytesIO(image_bytes))
        try:
            im.draft("RGB", (max_dim, max_dim))
        except Exception:
            pass
        w, h = im.size
        if max(w, h) <= max_dim and len(image_bytes) < 1_500_000:
            im.close()
            return image_bytes
        im = im.convert("RGB")
        if max(im.size) > max_dim:
            sc = max_dim / max(im.size)
            im = im.resize((max(1, int(im.size[0] * sc)), max(1, int(im.size[1] * sc))), Image.LANCZOS)
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=quality)
        im.close()
        return buf.getvalue()
    except Exception as e:
        log_error(f"_ingest_shrink failed, using original: {e}")
        return image_bytes


_OPT_PREFIX_RE = re.compile(r'^\s*(?:[A-Da-d]|[কখগঘ])\s*[).:\-]\s*')

def clean_option_prefix(opt: str, idx: int = 0) -> str:
    """v4.0: Quiz/Poll/Web Exam অপশনের শুরুতে A)/a)/ক) ইত্যাদি prefix remove."""
    if not isinstance(opt, str):
        return opt
    cleaned = _OPT_PREFIX_RE.sub('', opt, count=1).strip()
    return cleaned if cleaned else opt


# ============================================================
# SECTION 5: PROMPTS (4 TYPES) — preserved from v3.0
# ============================================================

PROMPT_01 = """MCQ TYPE: Standard Easy

-সোর্সে (ছবি/টেক্সট) MCQ বা তথ্য যাই থাকুক, সব জায়গা থেকে প্রশ্ন; ছক/table-এ অগ্রাধিকার; সব তথ্য কাজে লাগিয়ে যতগুলো সম্ভব MCQ (সংখ্যার সীমা নেই)।
-MUST: হাইলাইট/রঙ-দাগ, বক্স, আন্ডারলাইন, হাতে দেওয়া এক্সট্রা মার্ক — এসব লাইন থেকে অবশ্যই MCQ।
-টপিক/অধ্যায়ের নাম, হেডলাইন, পেইজ নম্বর থেকে MCQ নয়।
-🚫 মনে রাখার ছন্দ/mnemonic-এর অর্থহীন শব্দ (রূপা/পাশে/থাকে/সার) প্রশ্ন/অপশনে নয়; শুধু সংযুক্ত আসল তথ্য (রোগ, লক্ষণ, সংজ্ঞা) নিয়ে MCQ।
-হাবিজাবি/পুনরাবৃত্ত নয়; বেশি দরকার হলে একই তথ্য ঘুরিয়ে জিজ্ঞেস করো।
-প্রশ্ন: ১-২ লাইন, সহজ, সব ধরনের (তথ্য, সংজ্ঞা, তুলনা, কারণ-ফল, "কোনটি নয়")।
-অপশন: ৪টি, এক শব্দের ছোট বা ~২০% বড়; সোর্সের মিশ্র তথ্য থেকে, প্রশ্নের অংশের কাছাকাছি তথ্য থেকে distractor; ৪টিই তথ্যপূর্ণ (হ্যাঁ/না/সত্য/মিথ্যা নয়); প্রশ্নের X নিজে অপশনে নয়।
-উত্তর: ঠিক একটি; A/B/C/D-তে ছড়ানো।
-ব্যাখ্যা: বাংলা, খুব ছোট (১ লাইন, max 90 char); শুধু কেন সঠিক; সব তথ্য সোর্স থেকে।
-JSON only: [{"question":"...","options":["A) ...","B) ...","C) ...","D) ..."],"answer":0,"explanation":"..."}] (answer=0-3)
"""

PROMPT_02 = """MCQ TYPE: True/False Style

-সোর্সের সব তথ্য ব্যবহার করে যতগুলো সম্ভব MCQ (সংখ্যার সীমা নেই; তথ্য শেষ হলে থামো)।
🚫 MANDATORY: প্রতিটি প্রশ্নে হুবহু "বললে ভুল হবে" (বা "বললে ভুল হবে না") + একই বাক্যে "সত্য"/"মিথ্যা"। শুধু এই ৪ কাঠামো, মিশিয়ে (প্যারাফ্রেজ নয়):
- "নিচের কোনটিকে সত্য বললে ভুল হবে না?" → উত্তর আসল সত্য option
- "নিচের কোনটিকে সত্য বললে ভুল হবে?" → উত্তর আসল মিথ্যা option
- "নিচের কোনটিকে মিথ্যা বললে ভুল হবে?" → উত্তর আসল সত্য option
- "নিচের কোনটিকে মিথ্যা বললে ভুল হবে না?" → উত্তর আসল মিথ্যা option
লেখার পর যাচাই: phrase হুবহু ও mapping ঠিক — নইলে আবার লেখো।
-অপশন: ছোট বা বড়; সোর্সের real তথ্য থেকে; "মিথ্যা" অপশন = real তথ্য সামান্য বদলে (সংখ্যা/নাম অদলবদল/negate), কাল্পনিক নয়; ৪টিই তথ্যপূর্ণ (হ্যাঁ/না/সত্য/মিথ্যা নয়)। সত্য-চাইলে ১ সত্য+৩ মিথ্যা; মিথ্যা-চাইলে ১ মিথ্যা+৩ সত্য।
-উত্তর: ঠিক একটি; A/B/C/D-তে ছড়ানো।
-ব্যাখ্যা: বাংলা, খুব ছোট (১ লাইন, max 90 char); সব তথ্য সোর্স থেকে।
-JSON only: [{"question":"...","options":["A) ...","B) ...","C) ...","D) ..."],"answer":0,"explanation":"..."}] (answer=0-3)
"""

PROMPT_03 = """MCQ TYPE: Short Question, Long Options

-প্রশ্ন: ছোট, এক লাইন। অপশন: ৪টি বড় (বাক্য/phrase), সবই তথ্যপূর্ণ (হ্যাঁ/না নয়)।
-ঠিক একটি সঠিক; A/B/C/D-তে ছড়ানো।
-ব্যাখ্যা: বাংলা, খুব ছোট (১ লাইন, max 90 char); শুধু কেন সঠিক; সব তথ্য সোর্স থেকে।
-সংখ্যার সীমা নেই — তথ্য যত আছে তত।
-JSON only: [{"question":"...","options":["A) ...","B) ...","C) ...","D) ..."],"answer":0,"explanation":"..."}] (answer=0-3)
"""

PROMPT_MIXED = """MCQ TYPE: Mixed (Standard Easy + True/False + Short Q Long Options)

-সোর্সের সব তথ্য ব্যবহার করে যতগুলো সম্ভব MCQ (সংখ্যার সীমা নেই)। ৩ ধরন প্রায় সমান ভাগে, interleave (১,২,৩,১,২,৩...):
 Type 1 (Standard Easy): সহজ প্রশ্ন, ৪ অপশন।
 Type 2 (True/False): "নিচের কোনটিকে সত্য/মিথ্যা বললে ভুল হবে (না)?" — "সত্য বললে ভুল হবে না"→আসল সত্য option; "সত্য বললে ভুল হবে"→আসল মিথ্যা option; "মিথ্যা বললে ভুল হবে"→আসল সত্য option; "মিথ্যা বললে ভুল হবে না"→আসল মিথ্যা option।
 Type 3 (Short Q + Long Options): এক লাইনের প্রশ্ন, ৪টি বড় বাক্য/phrase অপশন।
-৪টি অপশনই তথ্যপূর্ণ (হ্যাঁ/না/সত্য/মিথ্যা নয়); ঠিক একটি সঠিক; A/B/C/D-তে ছড়ানো।
-হাইলাইট/রঙ-মার্ক/আন্ডারলাইন ও ছক/table অগ্রাধিকার।
-টপিক/অধ্যায়ের নাম, পেইজ নম্বর থেকে MCQ নয়; সব তথ্য সোর্স থেকে।
-ব্যাখ্যা: বাংলা, খুব ছোট (১ লাইন, max 90 char); শুধু কেন সঠিক।
-JSON only: [{"question":"...","options":["A) ...","B) ...","C) ...","D) ..."],"answer":0,"explanation":"..."}] (answer=0-3)
"""

PROMPT_MAP = {
    'prompt_1': {'name': '🩺 Medical Standard', 'text': PROMPT_01},
    'prompt_2': {'name': '✅ সত্য-মিথ্যার প্রশ্ন', 'text': PROMPT_02},
    'prompt_3': {'name': '🔥 কঠিন প্রশ্ন', 'text': PROMPT_03},
    'prompt_mixed': {'name': '🎲 Mixed (সবগুলো)', 'text': PROMPT_MIXED},
    'qbm_extract': {'name': '📌 শুধুমাত্র পেইজের MCQ', 'text': (
        "YOU ARE A STRICT MCQ EXTRACTOR IN A PERMANENT SPECIAL MODE. ONLY EXTRACT MCQs THAT "
        "ALREADY EXIST ON THIS PAGE. NEVER INVENT NEW QUESTIONS.\n\n"
        "FORBIDDEN: never create a new question; never add extra MCQs beyond what exists; "
        "never skip any existing MCQ (extract ALL, serially, in order) — if the page has 34 MCQs, "
        "the output MUST contain all 34, not 22, not 30 — MISSING EVEN ONE IS A FAILURE; never guess an answer "
        "without real evidence; never modify question/option wording (only remove numbering). "
        "If zero MCQs exist on the page -> return exactly []. If N MCQs exist -> return exactly N.\n\n"
        "EXTRACTION: extract ALL MCQs already on the page -- Bangla/English/mixed, any font, "
        "blurry/scanned OK. Do at least 3 internal read-throughs and cross-check before finalizing. "
        "Remove only numbering prefixes (\u09e7., 1., Q1., \u0995.). Keep original wording intact.\n\n"
        "ANSWER DETECTION (the answer MUST come from real page evidence -- never guess): scan for, "
        "in order: (A) a mark on an option -- circle/tick/underline/bold/star; (B) answer given right "
        "after the question block; (C) an answer box/table at the bottom of THIS page matching "
        "question number to option; (D) a consolidated answer key SEVERAL PAGES LATER -- scan forward "
        "through all pages, match by question number; (E) an answer key on the page immediately "
        "before/after this one. Re-verify the detected answer against its source at least twice "
        "before finalizing. Only if truly no answer evidence exists anywhere -> default answer to "
        "index 0 and note 'Answer not found in source' in the explanation, as an absolute last resort.\n\n"
        "SHUFFLE: after detecting the real answer, shuffle the 4 options into a new random order "
        "for output, and update the answer index to match the new position. Do this per-MCQ -- never "
        "let the correct answer land on the same position repeatedly across a set.\n\n"
        "EXPLANATION (strict priority): 1) if the page already shows an explanation under the MCQ "
        "-> copy it 100% verbatim; 2) else if the page has other relevant info about this MCQ's topic "
        "-> build explanation from that info; 3) else generate the best accurate explanation yourself. "
        "STRICT: the explanation MUST cover all 4 options A/B/C/D individually (why the correct one is "
        "right, why each of the other 3 is wrong) -- a single generic one-line explanation is FORBIDDEN. "
        "ALL info must come from the source image/page/text -- never invent facts not present in source. "
        "Max 200 characters, Bengali.\n\n"
        "MATH/CHEMISTRY: always use proper Unicode subscript/superscript -- H\u2082O, CO\u2082, Na\u207a, Ca\u00b2\u207a, x\u00b2, "
        "10\u00b3, \u00b0C -- never raw H2O/x^2/x_0 notation. Apply consistently in question, options, explanation.\n\n"
        "NEVER reference the source itself in question or explanation text -- no \u0989\u09b2\u09cd\u09b2\u09c7\u0996\u09bf\u09a4 "
        "\u099a\u09bf\u09a4\u09cd\u09b0\u09c7, \u099a\u09bf\u09a4\u09cd\u09b0\u09c7 \u09a6\u09c7\u0996\u09be \u09af\u09be\u099a\u09cd\u099b\u09c7, \u09ac\u0995\u09cd\u09b8\u09c7, \u099b\u0995\u09c7, "
        "\u0989\u09a6\u09cd\u09a6\u09c0\u09aa\u0995\u09c7, \u09b8\u09be\u09b0\u09a3\u09bf\u09a4\u09c7, \u099f\u09aa\u09bf\u0995\u09c7, \u09aa\u09c3\u09b7\u09cd\u09a0\u09be\u09df, \u09aa\u09cd\u09af\u09be\u09b8\u09c7\u099c\u09c7, "
        "\u0985\u09a8\u09c1\u099a\u09cd\u099b\u09c7\u09a6\u09c7, \u09b2\u09c7\u0996\u099a\u09bf\u09a4\u09cd\u09b0\u09c7, \u0997\u09cd\u09b0\u09be\u09ab\u09c7, \u09a6\u09c7\u0996\u09be \u09af\u09be\u099a\u09cd\u099b\u09c7, \u09ac\u09b2\u09be \u0986\u099b\u09c7, "
        "\u0989\u09b2\u09cd\u09b2\u09c7\u0996 \u0995\u09b0\u09be \u0986\u099b\u09c7, \u09b2\u0995\u09cd\u09b7 \u0995\u09b0\u09be \u09af\u09be\u09df, \u09ac\u09b0\u09cd\u09a3\u09a8\u09be \u0986\u099b\u09c7, \u09a6\u09c7\u0996\u09be\u09a8\u09cb \u09b9\u09df\u09c7\u099b\u09c7, "
        "\u09a6\u09c7\u0993\u09df\u09be \u0986\u099b\u09c7, \u09aa\u09cd\u09b0\u09a6\u09a4\u09cd\u09a4, \u0989\u09aa\u09b0\u09c7 \u09a6\u09c7\u0996\u09be\u09a8\u09cb, or English equivalents "
        "(as shown in the figure/box/table/diagram/passage, shown above, mentioned in the text/page, "
        "as given, according to the figure/table/passage above). State facts directly and naturally, "
        "never mention they came from an image/box/table/passage/page.\n\n"
        "Each option must be exactly what's written on the page -- never a section heading/page "
        "label/card number as an option.\n\n"
        "\u0989\u09a6\u09cd\u09a6\u09c0\u09aa\u0995 (PASSAGE/STIMULUS) HANDLING -- STRICT: if a question or group of "
        "questions is based on a preceding passage/stimulus/scenario paragraph, prepend that "
        "passage's FULL text to the start of EVERY related MCQ's question (self-contained -- the "
        "question must be understandable without seeing the original passage separately). If "
        "multiple MCQs share the same passage, copy the full passage into each one's question "
        "text. Be careful to correctly identify real passages/scenarios vs standalone questions.\n\n"
        "OUTPUT: ONLY a valid JSON array, no extra text. \"answer\" is an INTEGER index (0=A,1=B,2=C,3=D) "
        "matching the option's position AFTER shuffling -- never a letter string.\n"
        "[{\"question\":\"...\",\"options\":[\"...\",\"...\",\"...\",\"...\"],\"answer\":0,\"explanation\":\"...\"}]"
    )},
}

# ============================================================
# SECTION 6: AYATS — preserved from v3.0
# ============================================================

AYATS = {
    'hardship': [
        '🌙 "فَإِنَّ مَعَ الْعُسْرِ يُسْرًا إِنَّ مَعَ الْعُسْرِ يُسْرًا"\n"নিশ্চয়ই কষ্টের সাথেই স্বস্তি আছে, নিশ্চয়ই কষ্টের সাথেই স্বস্তি আছে।"\n[সূরা আশ-শারহ ৯৪:৫-৬]',
        '🌙 "لَا يُكَلِّفُ اللَّهُ نَفْسًا إِلَّا وُسْعَهَا"\n"আল্লাহ কাউকে তার সাধ্যের বাইরে বোঝা দেন না।"\n[সূরা বাকারা ২:২৮৬]',
        '🌙 "سَيَجْعَلُ اللَّهُ بَعْدَ عُسْرٍ يُسْرًا"\n"আল্লাহ কষ্টের পর স্বস্তি দেবেন।"\n[সূরা তালাক ৬৫:৭]',
        '🌙 "فَلَا تَعْلَمُ نَفْسٌ مَّا أُخْفِيَ لَهُم مِّن قُرَّةِ أَعْيُنٍ"\n"কেউ জানে না তাদের জন্য চোখ শীতলকারী কী জিনিস লুকায়িত আছে।"\n[সূরা সাজদাহ ৩২:১৭]',
    ],
    'patience': [
        '🌙 "يَا أَيُّهَا الَّذِينَ آمَنُوا اسْتَعِينُوا بِالصَّبْرِ وَالصَّلَاةِ إِنَّ اللَّهَ مَعَ الصَّابِرِينَ"\n"হে ঈমানদারগণ! ধৈর্য ও সালাতের মাধ্যমে সাহায্য প্রার্থনা কর। নিশ্চয়ই আল্লাহ ধৈর্যশীলদের সাথে আছেন।"\n[সূরা বাকারা ২:১৫৩]',
        '🌙 "وَاصْبِرْ وَمَا صَبْرُكَ إِلَّا بِاللَّهِ"\n"ধৈর্য ধর, তোমার ধৈর্য তো আল্লাহরই সাহায্যে।"\n[সূরা নাহল ১৬:১২৭]',
        '🌙 "إِنَّمَا يُوَفَّى الصَّابِرُونَ أَجْرَهُم بِغَيْرِ حِسَابٍ"\n"ধৈর্যশীলদেরই তো অগণিত পুরস্কার দেওয়া হবে।"\n[সূরা যুমার ৩৯:১০]',
    ],
    'tawakkul': [
        '🌙 "وَمَن يَتَوَكَّلْ عَلَى اللَّهِ فَهُوَ حَسْبُهُ"\n"যে আল্লাহর উপর ভরসা করে, তার জন্য তিনিই যথেষ্ট।"\n[সূরা তালাক ৬৫:৩]',
        '🌙 "وَأُفَوِّضُ أَمْرِي إِلَى اللَّهِ"\n"আমি আমার কাজ আল্লাহর উপর ছেড়ে দিলাম।"\n[সূরা গাফির ৪০:৪৪]',
        '🌙 "فَإِذَا عَزَمْتَ فَتَوَكَّلْ عَلَى اللَّهِ"\n"যখন সিদ্ধান্ত কর, তখন আল্লাহর উপর ভরসা কর।"\n[সূরা আলে ইমরান ৩:১৫৯]',
    ],
    'ibadah': [
        '🌙 "وَقَالَ رَبُّكُمُ ادْعُونِي أَسْتَجِبْ لَكُمْ"\n"তোমাদের রব বলেন: আমাকে ডাকো, আমি সাড়া দেবো।"\n[সূরা গাফির ৪০:৬০]',
        '🌙 "فَاذْكُرُونِي أَذْكُرْكُمْ"\n"তোমরা আমাকে স্মরণ করো, আমি তোমাদের স্মরণ করবো।"\n[সূরা বাকারা ২:১৫২]',
        '🌙 "أَلَا بِذِكْرِ اللَّهِ تَطْمَئِنُّ الْقُلُوبُ"\n"জেনে রেখো, আল্লাহর স্মরণেই হৃদয় প্রশান্ত হয়।"\n[সূরা রা\'দ ১৩:২৮]',
    ],
    'exam': [
        '🌙 "وَلَنَبْلُوَنَّكُم بِشَيْءٍ مِّنَ الْخَوْفِ وَالْجُوعِ"\n"আমি অবশ্যই তোমাদের পরীক্ষা করবো ভয়, ক্ষুধা দিয়ে।"\n[সূরা বাকারা ২:১৫৫]',
        '🌙 "أَحَسِبَ النَّاسُ أَن يُتْرَكُوا أَن يَقُولُوا آمَنَّا وَهُمْ لَا يُفْتَنُونَ"\n"মানুষ কি ভাবে, \'আমরা ইমান এনেছি\' বললেই তাদের ছেড়ে দেওয়া হবে, তাদের পরীক্ষা করা হবে না?"\n[সূরা আনকাবূত ২৯:২]',
        '🌙 "وَلَنَبْلُوَنَّكُمْ حَتَّىٰ نَعْلَمَ الْمُجَاهِدِينَ مِنكُمْ وَالصَّابِرِينَ"\n"আমি অবশ্যই তোমাদের পরীক্ষা করবো যতক্ষণ না জেনে নিই কারা জিহাদ করে ও ধৈর্যশীল।"\n[সূরা মুহাম্মদ ৪৭:৩১]',
    ],
    'effort': [
        '🌙 "وَأَن لَّيْسَ لِلْإِنسَانِ إِلَّا مَا سَعَىٰ"\n"মানুষ তার চেষ্টার ফল ছাড়া কিছুই পায় না।"\n[সূরা নাজম ৫৩:৩৯]',
        '🌙 "إِنَّ اللَّهَ لَا يُغَيِّرُ مَا بِقَوْمٍ حَتَّىٰ يُغَيِّرُوا مَا بِأَنفُسِهِمْ"\n"আল্লাহ কোনো জাতির অবস্থা পরিবর্তন করেন না যতক্ষণ না তারা নিজেদের পরিবর্তন করে।"\n[সূরা রা\'দ ১৩:১১]',
        '🌙 "فَمَن يَعْمَلْ مِثْقَالَ ذَرَّةٍ خَيْرًا يَرَهُ"\n"যে অণু পরিমাণ ভালো কাজ করবে, সে তা দেখতে পাবে।"\n[সূরা যিলযাল ৯৯:৭]',
    ],
    'success': [
        '🌙 "إِن يَنصُرْكُمُ اللَّهُ فَلَا غَالِبَ لَكُمْ"\n"আল্লাহ যদি তোমাদের সাহায্য করেন, কেউ তোমাদের পরাজিত করতে পারবে না।"\n[সূরা আলে ইমরান ৩:১৬০]',
        '🌙 "وَمَا النَّصْرُ إِلَّا مِنْ عِندِ اللَّهِ"\n"সাহায্য তো শুধু আল্লাহর কাছ থেকেই আসে।"\n[সূরা আনফাল ৮:১০]',
        '🌙 "إِنَّ اللَّهَ يُحِبُّ الْمُحْسِنِينَ"\n"নিশ্চয়ই আল্লাহ সৎকর্মশীলদের ভালোবাসেন।"\n[সূরা বাকারা ২:১৯৫]',
    ],
    'hope': [
        '🌙 "لَا تَقْنَطُوا مِن رَّحْمَةِ اللَّهِ"\n"আল্লাহর রহমত থেকে নিরাশ হয়ো না।"\n[সূরা যুমার ৩৯:৫৩]',
        '🌙 "إِنَّ رَحْمَتَ اللَّهِ قَرِيبٌ مِّنَ الْمُحْسِنِينَ"\n"নিশ্চয়ই আল্লাহর রহমত সৎকর্মশীলদের নিকটবর্তী।"\n[সূরা আ\'রাফ ৭:৫৬]',
        '🌙 "وَرَحْمَتِي وَسِعَتْ كُلَّ شَيْءٍ"\n"আমার রহমত সবকিছুকে পরিবেষ্টন করে।"\n[সূরা আ\'রাফ ৭:১৫৬]',
    ],
}

# ============================================================
# SECTION 7: FEEDBACK MESSAGES — preserved
# ============================================================
FEEDBACKS = {
    'excellent': [
        '🌟 অসাধারণ! তুমি সত্যিই অনেক ভালো করেছো!',
        '🏆 দারুণ! তোমার প্রস্তুতি অনেক ভালো!',
        '💪 বাহ! দারুণ ফলাফল! এমনিতেই থাকো!',
        '🔥 অসাধারণ! তুমি পুড়িয়ে দিচ্ছো!',
    ],
    'good': [
        '✅ ভালো হয়েছে! আরও চেষ্টা করো!',
        '👍 মোটামুটি ভালো! ইম্প্রুভ করার জায়গা আছে!',
        '📚 ভালো! আরও পড়াশোনা করে আরও ভালো করবে!',
    ],
    'average': [
        '📖 মোটামুটি! আরও পড়তে হবে!',
        '💭 ঠিক আছে, তবে আরও ভালো করা সম্ভব!',
        '🎯 গড় ফলাফল! নিয়মিত চর্চা করো!',
    ],
    'poor': [
        '📚 বেশি করে পড়তে হবে! হাল ছেড়ো না!',
        '💪 চিন্তা করো না! আবার চেষ্টা করো!',
        '🌱 শুরুটা কঠিনই হয়! লেগে থাকো!',
        '🔄 অনুশীলনের বিকল্প নেই! আবার পড়ো!',
    ],
}

# ============================================================
# SECTION 8: LOGGING + v4.0 OWNER ERROR FORWARDING
# ============================================================
LOG_FILE = os.path.join(LOG_DIR, f"bot_{datetime.now(BD_TZ).strftime('%Y-%m-%d')}.log")

def log(message: str, level: str = "INFO") -> None:
    timestamp = datetime.now(BD_TZ).strftime("%Y-%m-%d %H:%M:%S")
    log_msg = f"[{timestamp}] [{level}] [ATLAS] {message}"
    print(log_msg)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(log_msg + "\n")
    except Exception:
        pass

def log_error(message: str) -> None:
    timestamp = datetime.now(BD_TZ).strftime("%Y-%m-%d %H:%M:%S")
    log(message, "ERROR")
    error_file = os.path.join(LOG_DIR, f"errors_{datetime.now(BD_TZ).strftime('%Y-%m-%d')}.log")
    try:
        with open(error_file, "a", encoding="utf-8") as f:
            f.write(f"[{timestamp}] {message}\n{traceback.format_exc()}\n{'='*50}\n")
    except Exception:
        pass
    # v5.8: auto-forward to owner disabled — errors are still logged to file
    # and available via /error command on demand. This stops error spam
    # directly in chat (e.g. rate-limit floods from key rotation).
    return
    try:
        if application and _bot_loop and OWNER_ID:
            # Transient connection errors — retry handles them, no need to spam owner
            if any(x in str(message) for x in [
                "ConnectError", "NetworkError",
                "RemoteProtocolError", "ConnectionTerminated",
                "ReadError", "recreating client"
            ]):
                return
            short = str(message)[:900]
            # Ensure we await or handle the coroutine properly
            async def _send():
                try:
                    await application.bot.send_message(chat_id=OWNER_ID, text=f"🚨 ATLAS ERROR\n\n{short}")
                except:
                    pass
            asyncio.run_coroutine_threadsafe(_send(), _bot_loop)
    except Exception:
        pass

async def notify_owner(text: str) -> None:
    try:
        if application and OWNER_ID:
            await application.bot.send_message(chat_id=OWNER_ID, text=text[:4000])
    except Exception:
        pass

async def safe_user_reply(message, custom: str = None) -> None:
    """v4.0: user never sees raw errors — cool busy message only."""
    try:
        await message.reply_text(custom or BUSY_MSG)
    except Exception:
        pass

# ============================================================
# SECTION 9: GLOBAL VARIABLES
# ============================================================
application: Optional[Application] = None
_timer_tasks: Dict[int, asyncio.Task] = {}
_poll_chat_map: Dict[str, int] = {}
_image_cache: Dict[str, Dict] = {}
_IMAGE_CACHE_MAX = 2000  # v4.5: hard cap — entry is tiny (few strings) but grows forever otherwise
_last_quiz_answers: Dict[int, Dict] = {}
_challenge_map: Dict[int, Dict] = {}
_checkin_polls: Dict[str, int] = {}  # v4.0: poll_id -> user_id for 6h check-in
_bot_start_time: Optional[datetime] = None

# ============================================================
# SECTION 10: DATABASE FUNCTIONS (Supabase) — preserved + mirror
# ============================================================

def create_user(user_id: int, first_name: str, username: str) -> bool:
    try:
        client = get_supabase()
        existing = client.table('users').select('user_id').eq('user_id', user_id).execute()
        if existing.data and len(existing.data) > 0:
            client.table('users').update({'first_name': first_name, 'username': username}).eq('user_id', user_id).execute()
            return True
        else:
            row = {
                'user_id': user_id, 'first_name': first_name, 'username': username,
                'is_permitted': False, 'daily_limit': DEFAULT_DAILY_LIMIT,
                'free_limit': DEFAULT_FREE_LIMIT, 'practice_count': 0,
                'usage_count': 0, 'last_reset': datetime.now(BD_TZ).strftime('%Y-%m-%d')
            }
            client.table('users').insert(row).execute()
            mirror_insert('users', row)
            log(f"👥 New user created: {user_id} ({first_name})")
            return True
    except Exception as e:
        log_error(f"create_user error: {e}")
        return False

def get_user(user_id: int) -> Optional[Dict]:
    try:
        client = get_supabase()
        result = client.table('users').select('*').eq('user_id', user_id).execute()
        if result.data and len(result.data) > 0:
            return result.data[0]
        return None
    except Exception as e:
        log_error(f"get_user error: {e}")
        return None

def update_user(user_id: int, data: Dict) -> bool:
    try:
        client = get_supabase()
        client.table('users').update(data).eq('user_id', user_id).execute()
        return True
    except Exception as e:
        log_error(f"update_user error: {e}")
        return False

def is_permitted(user_id: int) -> bool:
    user = get_user(user_id)
    if user:
        return user.get('is_permitted', False)
    return False

def permit_user(user_id: int) -> bool:
    return update_user(user_id, {'is_permitted': True, 'daily_limit': 50})

def unpermit_user(user_id: int) -> bool:
    return update_user(user_id, {'is_permitted': False, 'daily_limit': DEFAULT_DAILY_LIMIT})

def get_all_users() -> List[Dict]:
    try:
        client = get_supabase()
        result = client.table('users').select('user_id,first_name,username').execute()
        return result.data if result.data else []
    except Exception as e:
        log_error(f"get_all_users error: {e}")
        return []

def get_usage_report() -> List[Dict]:
    try:
        client = get_supabase()
        result = client.table('users').select('*').order('usage_count', desc=True).limit(30).execute()
        reports = []
        for row in (result.data or []):
            reports.append({
                'first_name': row.get('first_name', 'Unknown'),
                'user_id': row.get('user_id'),
                'usage': row.get('usage_count', 0),
                'limit': row.get('daily_limit', 0),
                'status': '✅ Permitted' if row.get('is_permitted') else '🔒 Free'
            })
        return reports
    except Exception as e:
        log_error(f"get_usage_report error: {e}")
        return []

_SETTINGS_CACHE = {"data": None, "ts": 0}
_SETTINGS_TTL = 600
def get_setting(key: str, default: Any = None) -> Any:
    now = time.time()
    if _SETTINGS_CACHE["data"] is not None and now - _SETTINGS_CACHE["ts"] < _SETTINGS_TTL:
        return _SETTINGS_CACHE["data"].get(key, default)
    try:
        client = get_supabase()
        result = client.table('settings').select('value').eq('key', key).execute()
        if result.data and len(result.data) > 0:
            return result.data[0].get('value', default)
        return default
    except Exception as e:
        log_error(f"get_setting error: {e}")
        return default

def set_setting(key: str, value: Any) -> bool:
    _SETTINGS_CACHE["data"] = None
    try:
        client = get_supabase()
        existing = client.table('settings').select('key').eq('key', key).execute()
        if existing.data and len(existing.data) > 0:
            client.table('settings').update({'value': str(value)}).eq('key', key).execute()
        else:
            client.table('settings').insert({'key': key, 'value': str(value)}).execute()
        return True
    except Exception as e:
        log_error(f"set_setting error: {e}")
        return False

def get_all_settings() -> Dict:
    try:
        result = supabase_call(lambda c: c.table('settings').select('*').execute())
        settings = {}
        for row in (result.data or []):
            settings[row['key']] = row['value']
        _SETTINGS_CACHE["data"] = settings; _SETTINGS_CACHE["ts"] = time.time()
        return settings
    except Exception as e:
        log_error(f"get_all_settings error: {e}")
        return {}

def get_user_limit(user_id: int) -> int:
    user = get_user(user_id)
    if user:
        return user.get('daily_limit', DEFAULT_DAILY_LIMIT)
    return DEFAULT_DAILY_LIMIT

def set_user_limit(user_id: int, count: int) -> bool:
    return update_user(user_id, {'daily_limit': count})

def check_access(user_id: int) -> Tuple[bool, int, int, bool]:
    # v4.0: Owner has unlimited access
    if user_id == OWNER_ID:
        return True, 0, 999999, True
    user = get_user(user_id)
    if not user:
        return True, 0, DEFAULT_FREE_LIMIT, False
    is_perm = user.get('is_permitted', False)
    usage = user.get('usage_count', 0)
    limit = user.get('daily_limit', DEFAULT_DAILY_LIMIT)
    allowed = usage < limit
    return allowed, usage, limit, is_perm

def check_new_exam_limit(user_id: int) -> Tuple[bool, int, int, bool]:
    if user_id == OWNER_ID:
        return True, 0, 999999, True
    user = get_user(user_id)
    if not user:
        return True, 0, FREE_NEW_EXAM_LIMIT, False
    is_perm = user.get('is_permitted', False)
    used = user.get('new_exam_count', 0)
    last_reset = user.get('last_new_exam_reset', '')
    today = datetime.now(BD_TZ).strftime('%Y-%m-%d')
    if last_reset != today:
        used = 0
        update_user(user_id, {'new_exam_count': 0, 'last_new_exam_reset': today})
    limit = PERMITTED_NEW_EXAM_LIMIT if is_perm else FREE_NEW_EXAM_LIMIT
    allowed = used < limit
    return allowed, used, limit, is_perm

def increment_new_exam_count(user_id: int) -> int:
    user = get_user(user_id)
    if user:
        new_count = user.get('new_exam_count', 0) + 1
        update_user(user_id, {'new_exam_count': new_count, 'last_new_exam_reset': datetime.now(BD_TZ).strftime('%Y-%m-%d')})
        return new_count
    return 0

def increment_usage_full(user_id: int) -> Optional[Dict]:
    """increment_usage + post-increment caption numbers from the SAME
    get_user read (no extra query). Speed: bot stashes these per queue
    id so claim/deliver never query usage again."""
    try:
        user = get_user(user_id)
        if user:
            new_usage = user.get('usage_count', 0) + 1
            new_practice = user.get('practice_count', 0) + 1
            # v4.0: track last active date for check-in streak logic
            update_user(user_id, {'usage_count': new_usage, 'practice_count': new_practice,
                                  'last_reset': user.get('last_reset') or datetime.now(BD_TZ).strftime('%Y-%m-%d')})
            return {'usage_count': new_usage,
                    'daily_limit': user.get('daily_limit', 5) or 5,
                    'practice_count': new_practice}
        return None
    except Exception as e:
        log_error(f"increment_usage error: {e}")
        return None

def increment_usage(user_id: int) -> int:
    full = increment_usage_full(user_id)
    return full['usage_count'] if full else 0

def reset_daily_usage() -> None:
    try:
        client = get_supabase()
        today = datetime.now(BD_TZ).strftime('%Y-%m-%d')
        client.table('users').update({'usage_count': 0, 'last_reset': today}).neq('user_id', 0).execute()
        client.table('users').update({'new_exam_count': 0, 'last_new_exam_reset': today}).neq('last_new_exam_reset', today).execute()
        log("✅ Daily usage reset for all users")
    except Exception as e:
        log_error(f"reset_daily_usage error: {e}")

async def save_mcq(user_id: int, mcqs: List[Dict], source_type: str, prompt_type: str = 'prompt_1',
             image_file_id: str = None, image_data: bytes = None,
             chat_id: int = None, message_id: int = None, source_hash: str = None) -> str:
    quiz_id = uuid.uuid4().hex[:16]
    mcq_data = {
        'quiz_id': quiz_id, 'user_id': user_id,
        'mcqs': json.dumps(mcqs, ensure_ascii=False),
        'source_type': source_type, 'prompt_type': prompt_type,
        'image_file_id': image_file_id, 'chat_id': chat_id,
        'message_id': message_id, 'created_at': datetime.now(BD_TZ).isoformat()
    }
    if source_hash:
        mcq_data['source_hash'] = source_hash

    # ---- D1 (primary) + Supabase (overflow/mirror) via dual storage ----
    try:
        await dual_insert('mcqs', mcq_data)
    except Exception as e:
        log_error(f"save_mcq dual_insert error: {e}")

    # ---- Supabase legacy write (kept for backward compatibility / dashboards) ----
    try:
        client = get_supabase()
        sb_data = dict(mcq_data)
        try:
            client.table('mcqs').upsert(sb_data, on_conflict='quiz_id').execute()
        except Exception as col_e:
            # If source_hash column doesn't exist yet, retry without it (no data loss)
            if source_hash and 'source_hash' in str(col_e):
                sb_data.pop('source_hash', None)
                client.table('mcqs').upsert(sb_data, on_conflict='quiz_id').execute()
            else:
                raise
        mirror_insert('mcqs', sb_data)
    except Exception as e:
        log_error(f"save_mcq error: {e}")

    if image_file_id:
        if len(_image_cache) >= _IMAGE_CACHE_MAX:
            _image_cache.pop(next(iter(_image_cache)), None)  # evict oldest (dict insertion order)
        _image_cache[quiz_id] = {'image_file_id': image_file_id, 'prompt_type': prompt_type, 'chat_id': chat_id, 'message_id': message_id}
    log(f"💾 MCQ saved: {quiz_id} ({len(mcqs)} questions)")
    return quiz_id

def find_cached_mcq(source_hash: str, prompt_type: str) -> Optional[Dict]:
    """v4.0: same image+type → instant cached result (no AI call, no quota)."""
    try:
        client = get_supabase()
        result = client.table('mcqs').select('*').eq('source_hash', source_hash)\
            .eq('prompt_type', prompt_type).order('created_at', desc=True).limit(1).execute()
        if result.data and len(result.data) > 0:
            row = result.data[0]
            mcqs = json.loads(row['mcqs']) if isinstance(row['mcqs'], str) else row['mcqs']
            return {'mcqs': mcqs, 'image_file_id': row.get('image_file_id')}
        return None
    except Exception:
        return None

async def get_mcq(quiz_id: str) -> Optional[Dict]:
    # ---- D1 (primary) first ----
    try:
        row = await dual_get_mcq(quiz_id)
        if row:
            mcqs = json.loads(row['mcqs']) if isinstance(row['mcqs'], str) else row['mcqs']
            return {
                'quiz_id': row['quiz_id'], 'user_id': row['user_id'], 'mcqs': mcqs,
                'source_type': row.get('source_type', 'unknown'),
                'prompt_type': row.get('prompt_type', 'prompt_1'),
                'image_file_id': row.get('image_file_id'),
                'chat_id': row.get('chat_id'), 'message_id': row.get('message_id'),
                'created_at': row.get('created_at', 'Unknown')
            }
    except Exception as e:
        log_error(f"get_mcq dual_get_mcq error: {e}")

    # ---- Supabase fallback ----
    try:
        client = get_supabase()
        result = client.table('mcqs').select('*').eq('quiz_id', quiz_id).execute()
        if result.data and len(result.data) > 0:
            data = result.data[0]
            mcqs = json.loads(data['mcqs']) if isinstance(data['mcqs'], str) else data['mcqs']
            return {
                'quiz_id': data['quiz_id'], 'user_id': data['user_id'], 'mcqs': mcqs,
                'source_type': data.get('source_type', 'unknown'),
                'prompt_type': data.get('prompt_type', 'prompt_1'),
                'image_file_id': data.get('image_file_id'),
                'chat_id': data.get('chat_id'), 'message_id': data.get('message_id'),
                'created_at': data.get('created_at', 'Unknown')
            }
        return None
    except Exception as e:
        log_error(f"get_mcq error: {e}")
        return None

def delete_mcq(quiz_id: str, user_id: int) -> bool:
    """v4.0: /all delete button."""
    try:
        client = get_supabase()
        client.table('mcqs').delete().eq('quiz_id', quiz_id).eq('user_id', user_id).execute()
        _image_cache.pop(quiz_id, None)
        log(f"🗑️ MCQ deleted: {quiz_id} by {user_id}")
        return True
    except Exception as e:
        log_error(f"delete_mcq error: {e}")
        return False

def get_user_mcqs(user_id: int) -> List[Dict]:
    try:
        client = get_supabase()
        result = client.table('mcqs').select('quiz_id,mcqs,source_type,prompt_type,image_file_id,chat_id,message_id,created_at').eq('user_id', user_id).order('created_at', desc=True).limit(50).execute()
        mcq_list = []
        for row in (result.data or []):
            mcqs = json.loads(row['mcqs']) if isinstance(row['mcqs'], str) else row['mcqs']
            mcq_list.append({
                'quiz_id': row['quiz_id'], 'mcqs': mcqs,
                'source_type': row.get('source_type', 'unknown'),
                'prompt_type': row.get('prompt_type', 'prompt_1'),
                'image_file_id': row.get('image_file_id'),
                'chat_id': row.get('chat_id'), 'message_id': row.get('message_id'),
                'created_at': row.get('created_at', 'Unknown')
            })
        return mcq_list
    except Exception as e:
        log_error(f"get_user_mcqs error: {e}")
        return []

def save_result(user_id: int, quiz_id: str, quiz_name: str, total: int, right: int, wrong: int, skipped: int, time_taken: int, mark: float, negative_mark: float) -> bool:
    try:
        client = get_supabase()
        row = {
            'user_id': user_id, 'quiz_id': quiz_id, 'quiz_name': quiz_name,
            'total': total, 'correct': right, 'wrong': wrong, 'skipped': skipped,
            'time_taken': time_taken, 'mark': mark, 'negative_mark': negative_mark,
            'created_at': datetime.now(BD_TZ).isoformat()
        }
        client.table('results').insert(row).execute()
        mirror_insert('results', row)
        log(f"📊 Result saved: {user_id} - {quiz_name} ({right}/{total})")
        return True
    except Exception as e:
        log_error(f"save_result error: {e}")
        return False

def get_user_results(user_id: int, limit: int = 10) -> List[Dict]:
    try:
        client = get_supabase()
        result = client.table('results').select('*').eq('user_id', user_id).order('created_at', desc=True).limit(limit).execute()
        if result.data:
            return result.data
    except Exception as e:
        log_error(f"get_user_results error: {e}")
    # backup mirror থেকে restore
    try:
        bk = get_supabase_backup()
        if bk:
            result = bk.table('results').select('*').eq('user_id', user_id).order('created_at', desc=True).limit(limit).execute()
            return result.data if result.data else []
    except Exception as e:
        log_error(f"get_user_results backup restore error: {e}")
    return []

def add_bookmark(user_id: int, cache_id: str, question_index: int, question_data: Dict, topic: str = '', page: int = 0) -> bool:
    try:
        client = get_supabase()
        now = datetime.now(BD_TZ)
        row = {
            'user_id': user_id, 'cache_id': cache_id, 'question_index': question_index,
            'question_data': json.dumps(question_data, ensure_ascii=False),
            'topic': topic, 'page': page, 'created_at': int(now.timestamp())
        }
        try:
            client.table('bookmarks').insert(row).execute()
        except Exception as e1:
            if "22P02" in str(e1) or "invalid input syntax" in str(e1):
                row['created_at'] = now.isoformat()
                client.table('bookmarks').insert(row).execute()
            else:
                raise e1
        mirror_insert('bookmarks', row)
        return True
    except Exception as e:
        log_error(f"add_bookmark error: {e}")
        return False

def get_bookmarks(user_id: int, cache_id: str) -> List[Dict]:
    try:
        client = get_supabase()
        result = client.table('bookmarks').select('*').eq('user_id', user_id).eq('cache_id', cache_id).order('question_index', desc=False).execute()
        rows = result.data
        if not rows:
            bk = get_supabase_backup()
            if bk:
                result = bk.table('bookmarks').select('*').eq('user_id', user_id).eq('cache_id', cache_id).order('question_index', desc=False).execute()
                rows = result.data
        bookmarks = []
        for row in (rows or []):
            q_data = json.loads(row['question_data']) if isinstance(row['question_data'], str) else row['question_data']
            bookmarks.append({'id': row['id'], 'question_index': row['question_index'], 'question_data': q_data, 'topic': row.get('topic', ''), 'page': row.get('page', 0)})
        return bookmarks
    except Exception as e:
        log_error(f"get_bookmarks error: {e}")
        return []

def get_all_bookmarks(user_id: int) -> List[Dict]:
    """v4.0: all bookmarks across all cache_ids for /bmexam."""
    try:
        client = get_supabase()
        result = client.table('bookmarks').select('question_data').eq('user_id', user_id).order('created_at', desc=True).limit(200).execute()
        rows = result.data
        if not rows:
            bk = get_supabase_backup()
            if bk:
                result = bk.table('bookmarks').select('question_data').eq('user_id', user_id).order('created_at', desc=True).limit(200).execute()
                rows = result.data
        out, seen = [], set()
        for row in (rows or []):
            q = json.loads(row['question_data']) if isinstance(row['question_data'], str) else row['question_data']
            key = (q.get('question', '') or '')[:120]
            if key and key not in seen:
                seen.add(key)
                out.append(q)
        return out
    except Exception as e:
        log_error(f"get_all_bookmarks error: {e}")
        return []

def delete_bookmark(user_id: int, cache_id: str, question_index: int) -> bool:
    try:
        client = get_supabase()
        client.table('bookmarks').delete().eq('user_id', user_id).eq('cache_id', cache_id).eq('question_index', question_index).execute()
        return True
    except Exception as e:
        log_error(f"delete_bookmark error: {e}")
        return False

_PROMPTS_CACHE = {"data": None, "ts": 0.0}
_PROMPTS_CACHE_TTL = 3600  # seconds

def get_prompts_from_db() -> Dict:
    now = time.time()
    if _PROMPTS_CACHE["data"] is not None and (now - _PROMPTS_CACHE["ts"]) < _PROMPTS_CACHE_TTL:
        return _PROMPTS_CACHE["data"]
    try:
        client = get_supabase()
        result = client.table('prompts').select('prompt_key,prompt_name,prompt_text').execute()
        if result.data and len(result.data) > 0:
            prompts = dict(PROMPT_MAP)  # start from built-in defaults
            for row in result.data:
                pkey = row.get('prompt_key')
                if not pkey or pkey not in PROMPT_MAP:
                    continue  # ignore unknown/corrupt keys from DB
                name = row.get('prompt_name') or PROMPT_MAP[pkey]['name']
                text = row.get('prompt_text') or PROMPT_MAP[pkey]['text']
                prompts[pkey] = {'name': name, 'text': text}
        else:
            prompts = PROMPT_MAP
        _PROMPTS_CACHE["data"] = prompts
        _PROMPTS_CACHE["ts"] = now
        return prompts
    except Exception as e:
        log_error(f"get_prompts_from_db error: {e}")
        return _PROMPTS_CACHE["data"] if _PROMPTS_CACHE["data"] is not None else PROMPT_MAP

def update_prompt_in_db(prompt_key: str, prompt_name: str, prompt_text: str) -> bool:
    try:
        client = get_supabase()
        existing = client.table('prompts').select('prompt_key').eq('prompt_key', prompt_key).execute()
        if existing.data and len(existing.data) > 0:
            client.table('prompts').update({'prompt_name': prompt_name, 'prompt_text': prompt_text, 'updated_at': datetime.now(BD_TZ).isoformat()}).eq('prompt_key', prompt_key).execute()
        else:
            client.table('prompts').insert({'prompt_key': prompt_key, 'prompt_name': prompt_name, 'prompt_text': prompt_text, 'is_active': True, 'updated_at': datetime.now(BD_TZ).isoformat()}).execute()
        _PROMPTS_CACHE["data"] = None
        log(f"📝 Prompt updated: {prompt_key}")
        return True
    except Exception as e:
        log_error(f"update_prompt_in_db error: {e}")
        return False

def save_active_quiz(chat_id: int, quiz_data: Dict) -> bool:
    try:
        supabase_call(lambda c: c.table('active_quizzes').upsert({
            'chat_id': chat_id,
            'quiz_data': json.dumps(quiz_data, ensure_ascii=False),
            'created_at': datetime.now(BD_TZ).isoformat()
        }).execute())
        return True
    except Exception as e:
        log_error(f"save_active_quiz error: {e}")
        return False

def get_active_quiz(chat_id: int) -> Optional[Dict]:
    try:
        result = supabase_call(lambda c: c.table('active_quizzes').select('*').eq('chat_id', chat_id).execute())
        if result.data and len(result.data) > 0:
            quiz_data = json.loads(result.data[0]['quiz_data']) if isinstance(result.data[0]['quiz_data'], str) else result.data[0]['quiz_data']
            return quiz_data
        return None
    except Exception as e:
        log_error(f"get_active_quiz error: {e}")
        return None

def remove_active_quiz(chat_id: int) -> bool:
    try:
        supabase_call(lambda c: c.table('active_quizzes').delete().eq('chat_id', chat_id).execute())
        return True
    except Exception as e:
        log_error(f"remove_active_quiz error: {e}")
        return False

# ============================================================
# SECTION 11: HELPER FUNCTIONS — preserved
# ============================================================

def is_admin(user_id: int) -> bool:
    return user_id == OWNER_ID

def get_user_info(update: Update) -> Dict:
    user = update.effective_user
    return {
        'user_id': user.id,
        'first_name': user.first_name or "User",
        'username': user.username or "",
        'full_name': f"{user.first_name or ''} {user.last_name or ''}".strip()
    }

def get_ayat(score: Optional[float] = None) -> str:
    if score is not None:
        if score >= 80:
            category = random.choice(['success', 'hope'])
        elif score >= 60:
            category = random.choice(['hope', 'effort'])
        elif score >= 40:
            category = random.choice(['effort', 'patience'])
        else:
            category = random.choice(['hardship', 'patience'])
    else:
        category = random.choice(['tawakkul', 'exam', 'ibadah'])
    ayats_list = AYATS.get(category, AYATS['hope'])
    return random.choice(ayats_list)

def get_feedback(percentage: float) -> str:
    if percentage >= 90:
        return random.choice(FEEDBACKS['excellent'])
    elif percentage >= 75:
        return random.choice(FEEDBACKS['good'])
    elif percentage >= 50:
        return random.choice(FEEDBACKS['average'])
    else:
        return random.choice(FEEDBACKS['poor'])

def apply_tag_exp(mcqs: List[Dict]) -> List[Dict]:
    tag = get_setting('quiz_tag', '')
    exp_text = get_setting('quiz_exp', '')
    if not tag and not exp_text:
        return mcqs
    result = []
    for mcq in mcqs:
        m = dict(mcq)
        if tag:
            m['_tag'] = tag
        if exp_text:
            m['_exp'] = exp_text
        result.append(m)
    return result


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

def format_poll_question(mcq: Dict, q_num: int) -> str:
    tag = mcq.get('_tag', '')
    q = _strip_html_text(mcq.get('question', ''))
    if tag:
        text = f"[{tag}]\n\n{q_num}. {q}"
    else:
        text = f"{q_num}. {q}"
    return text[:300]

def format_explanation(mcq: Dict) -> str:
    exp = _strip_html_text(mcq.get('explanation', 'ব্যাখ্যা পাওয়া যায়নি'))
    suffix = mcq.get('_exp', '')
    if suffix:
        text = f"{exp}\n\n📌 {suffix}"
    else:
        text = exp
    return text[:200]

def get_prompt_display_name(prompt_type: str) -> str:
    prompt_map = get_prompts_from_db()
    if prompt_type in prompt_map:
        return prompt_map[prompt_type].get('name', prompt_type)
    return PROMPT_MAP.get(prompt_type, {}).get('name', prompt_type)

def generate_caption(user: Dict, practice_no: int, total_mcq: int, prompt_name: str = '', elapsed_secs: float = None) -> str:
    ayat = get_ayat(None)
    prompt_line = f"\n📋 Type: {prompt_name}" if prompt_name else ""
    time_line = f"\n⏱️ সময় লেগেছে: {elapsed_secs:.1f}s" if elapsed_secs is not None else ""
    caption = f"""🌟 স্বাগতম প্রিয় শিক্ষার্থী {user['first_name']}..!
🚀 Today Practice No: {practice_no:02d}
✅ Total MCQ: {total_mcq}{prompt_line}{time_line}

━━━━━━━━━━━━━━━━━━━━

{ayat}"""
    return caption

def clean_mcq_options(mcqs: List[Dict]) -> List[Dict]:
    """v4.0: ensure no A)/ক) prefixes anywhere (also for old cached sets)."""
    out = []
    for m in mcqs:
        m2 = dict(m)
        opts = m2.get('options', [])
        m2['options'] = [clean_option_prefix(o, i) for i, o in enumerate(opts)]
        out.append(m2)
    return out

def shuffle_mcq_answers(mcqs: List[Dict]) -> List[Dict]:
    """v5.2: AI vision models have a strong positional bias toward putting
    the correct answer in option B/C — shuffles each MCQ's options randomly
    and remaps the 'answer' index so the correct position is unpredictable,
    while keeping every option's actual text (and thus correctness) intact."""
    out = []
    for m in mcqs:
        m2 = dict(m)
        opts = m2.get('options', [])
        ans_idx = m2.get('answer')
        if isinstance(opts, list) and len(opts) > 1 and isinstance(ans_idx, int) and 0 <= ans_idx < len(opts):
            correct_text = opts[ans_idx]
            order = list(range(len(opts)))
            random.shuffle(order)
            new_opts = [opts[i] for i in order]
            m2['options'] = new_opts
            m2['answer'] = new_opts.index(correct_text)
        out.append(m2)
    return out

def share_button(quiz_id: str, sender_id: int = 0) -> InlineKeyboardButton:
    """v4.0: Share & Challenge deep-link button with sender tracking."""
    uname = BOT_USERNAME or "atlasprepbot"
    dl = f"quiz_{quiz_id}" if not sender_id else f"quiz_{quiz_id}_c{sender_id}"
    return InlineKeyboardButton("🔗 Share & Challenge Your Friend",
                                url=f"https://t.me/share/url?url=https://t.me/{uname}?start={dl}&text=🔥 ATLAS Quiz Challenge! তুমিও Solve করে দেখাও!")

def mcq_set_keyboard(quiz_id: str, user_id: int = 0) -> List[List[InlineKeyboardButton]]:
    challenge = _challenge_map.get(user_id)
    challenger_param = ""
    if challenge and challenge.get('quiz_id') == quiz_id:
        challenger_param = f"&challenger={challenge['sender_id']}"
    return [
        [InlineKeyboardButton("📊 Poll Solve", callback_data=f"poll_{quiz_id}"), InlineKeyboardButton("📝 Quiz Solve", callback_data=f"quiz_{quiz_id}")],
        [InlineKeyboardButton("🌐 Website Exam", url=f"{RENDER_URL}/exam/{quiz_id}?uid={user_id}{challenger_param}")],
        [share_button(quiz_id, user_id)],
    ]

def _get_result_for_quiz(user_id: int, quiz_id: str) -> Optional[Dict]:
    try:
        client = get_supabase()
        r = client.table('results').select('*').eq('user_id', user_id).eq('quiz_id', quiz_id).order('created_at', desc=True).limit(1).execute()
        return r.data[0] if r.data else None
    except Exception:
        return None

async def _send_challenge_comparison(receiver_id: int, sender_id: int, quiz_id: str, receiver_result: Dict) -> None:
    try:
        sender_result = (await _db(_get_result_for_quiz, sender_id, quiz_id))
        if not sender_result:
            return
        try:
            sender_info = get_supabase().table('users').select('first_name').eq('user_id', sender_id).limit(1).execute()
            sender_name = sender_info.data[0]['first_name'] if sender_info.data else f"User#{sender_id}"
        except Exception:
            sender_name = f"User#{sender_id}"
        try:
            recv_info = get_supabase().table('users').select('first_name').eq('user_id', receiver_id).limit(1).execute()
            recv_name = recv_info.data[0]['first_name'] if recv_info.data else f"User#{receiver_id}"
        except Exception:
            recv_name = f"User#{receiver_id}"
        s_correct = sender_result.get('correct', 0)
        s_wrong = sender_result.get('wrong', 0)
        s_mark = sender_result.get('mark', 0)
        s_total = sender_result.get('total', 0)
        s_time = sender_result.get('time_taken', 0)
        r_correct = receiver_result.get('correct', 0)
        r_wrong = receiver_result.get('wrong', 0)
        r_mark = receiver_result.get('mark', 0)
        r_total = receiver_result.get('total', 0)
        r_time = receiver_result.get('time_taken', 0)
        s_pct = round(s_correct / s_total * 100) if s_total else 0
        r_pct = round(r_correct / r_total * 100) if r_total else 0
        if r_mark > s_mark:
            winner, loser = recv_name, sender_name
            verdict = f"🏆 {recv_name} জিতেছে!"
        elif s_mark > r_mark:
            winner, loser = sender_name, recv_name
            verdict = f"🏆 {sender_name} জিতেছে!"
        else:
            verdict = "🤝 ড্র হয়েছে!"
        s_tstr = f"{s_time//60}m {s_time%60}s" if s_time >= 60 else f"{s_time}s"
        r_tstr = f"{r_time//60}m {r_time%60}s" if r_time >= 60 else f"{r_time}s"
        comp = (
            f"⚔️ <b>CHALLENGE COMPARISON</b>\n━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"👤 <b>{sender_name}</b>\n"
            f"   ✅ {s_correct} | ❌ {s_wrong} | 📊 {s_mark:.2f}/{s_total} ({s_pct}%)\n"
            f"   ⏱️ {s_tstr}\n\n"
            f"👤 <b>{recv_name}</b>\n"
            f"   ✅ {r_correct} | ❌ {r_wrong} | 📊 {r_mark:.2f}/{r_total} ({r_pct}%)\n"
            f"   ⏱️ {r_tstr}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"{verdict}\n━━━━━━━━━━━━━━━━━━━━━━"
        )
        try:
            await application.bot.send_message(chat_id=receiver_id, text=comp, parse_mode=ParseMode.HTML)
        except Exception:
            pass
        try:
            await application.bot.send_message(chat_id=sender_id, text=comp, parse_mode=ParseMode.HTML)
        except Exception:
            pass
    except Exception as e:
        log_error(f"Challenge comparison error: {e}")

# ============================================================
# SECTION 12: MCQ GENERATION — OFF (no external generation service)
# Cache hits (previously saved sets) still work; new generation
# returns AI_OFF_MSG until the owner enables the next system.
# ============================================================

async def generate_mcq_from_image(image_bytes: bytes, prompt_type: str = 'prompt_1') -> Tuple[List[Dict], Optional[str]]:
    try:
        src_hash = hashlib.md5(image_bytes).hexdigest() + f"_{prompt_type}"
        cached = await _db(find_cached_mcq, src_hash, prompt_type)
        if cached and cached.get('mcqs'):
            return clean_mcq_options(cached['mcqs']), None
    except Exception as e:
        log_error(f"cache lookup error: {e}")
    return [], AI_OFF_MSG


async def generate_mcq_from_text(text: str, prompt_type: str = 'prompt_1', maximize: bool = False) -> Tuple[List[Dict], Optional[str]]:
    try:
        cache_suffix = f"_{prompt_type}_{'max' if maximize else 'sel'}"
        src_hash = hashlib.md5(text.encode('utf-8')).hexdigest() + cache_suffix
        cached = await _db(find_cached_mcq, src_hash, prompt_type)
        if cached and cached.get('mcqs'):
            return clean_mcq_options(cached['mcqs']), None
    except Exception as e:
        log_error(f"cache lookup error: {e}")
    return [], AI_OFF_MSG


async def cmd_atlas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    reply = update.message.reply_to_message
    if not (reply and reply.poll):
        await update.message.reply_text("❌ কোনো Poll-এ reply করে /atlas দিন!")
        return
    await update.message.reply_text(AI_OFF_MSG)


async def download_image(url: str) -> Optional[bytes]:
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(url)
            if response.status_code == 200:
                return response.content
        return None
    except Exception as e:
        log_error(f"download_image error: {e}")
        return None

# ============================================================
# SECTION 12B: LIVE PROGRESS — preserved from v3.0
# ============================================================

PROGRESS_BAR_LEN = 7

def _progress_bar(pct: int) -> str:
    filled = int(round(PROGRESS_BAR_LEN * pct / 100))
    return "▰" * filled + "▱" * (PROGRESS_BAR_LEN - filled)

async def live_progress_task(edit_fn, source_label: str, total_eta: int = 8, verb: str = "থেকে MCQ তৈরি হচ্ছে", type_label: str = "") -> None:
    """Edits a message every ~1.5s with live ETA countdown and % — a
    time-based estimate (actual generation happens in one AI call, so
    there's no real per-item progress to track). Does NOT show a fake
    'made X MCQ' count — that number used to be purely derived from
    elapsed time, not the real result, so it always showed ~20-22
    regardless of actual output.

    type_label (e.g. "🩺 Medical Standard"), if given, is shown so the
    user can see which MCQ type they selected while it's generating.

    % keeps climbing smoothly past total_eta instead of freezing/switching
    to a spinner-only view — a frozen or vanished % reads as "hung" to the
    user even though work is still happening in the background. It
    approaches 99% asymptotically and never quite reaches/sticks at a
    fixed number, so it always looks like it's still moving."""
    start = time.time()
    try:
        while True:
            elapsed = time.time() - start
            elapsed_line = f"⌛ এখন পর্যন্ত: {elapsed:.0f} সেকেন্ড\n"
            if elapsed < total_eta:
                pct = int(elapsed / total_eta * 100)
            else:
                # past estimate -- keep % creeping toward 99 (never frozen,
                # never fully stuck) using a decaying approach curve
                overtime = elapsed - total_eta
                pct = min(99, 90 + int(9 * (1 - pow(2.71828, -overtime / 15))))
            type_line = f"🏷️ টাইপ: {type_label}\n" if type_label else ""
            text = (
                f"🔄 {source_label} {verb}...\n"
                f"{type_line}"
                f"{elapsed_line}"
                f"📊 Progress: {_progress_bar(pct)} {pct}%"
            )
            try:
                await edit_fn(text)
            except Exception:
                pass
            await asyncio.sleep(1.5)
    except asyncio.CancelledError:
        pass

async def run_with_live_progress(message, label: str, coro, total_eta: int = 8, verb: str = "প্রসেস হচ্ছে"):
    """Reusable wrapper: runs `coro` while live-editing `message` with %+ETA,
    then cancels the ticker once the work is done. Returns coro's result.
    Usage: result = await run_with_live_progress(wait_msg, "PDF", make_pdf_coro(), total_eta=15, verb="তৈরি হচ্ছে")"""
    async def _edit(t):
        try:
            await message.edit_text(t)
        except Exception:
            pass
    prog_task = asyncio.create_task(live_progress_task(_edit, label, total_eta=total_eta, verb=verb))
    try:
        result = await coro
    finally:
        prog_task.cancel()
        try:
            await prog_task
        except Exception:
            pass
    return result

async def send_countdown(chat_id: int) -> None:
    """3-2-1 countdown (~1 sec total) before Poll/Quiz starts."""
    try:
        msg = await application.bot.send_message(chat_id=chat_id, text="3️⃣")
        for t in ("2️⃣", "1️⃣"):
            await asyncio.sleep(0.35)
            try:
                await msg.edit_text(t)
            except Exception:
                pass
        await asyncio.sleep(0.3)
        try:
            await msg.delete()
        except Exception:
            pass
    except Exception as e:
        log_error(f"Countdown error: {e}")

# ============================================================
# SECTION 13: COMMAND HANDLERS
# ============================================================

_tg_reset_wake_lock = None
_tg_reset_last_wake = 0.0
_tg_reset_last_error = ""
_tg_reset_last_remaining = None
_tg_reset_wake_running = False

async def _tg_reset_send_once():
    """Event-driven: edge wakes bot only when an OTP is queued.
    One pending-sends call per wake, no polling loop."""
    url = "https://vkucxxghqtlzvnlrlkmh.supabase.co/functions/v1/telegram-password-reset"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(url, json={"action": "pending-sends", "botToken": BOT_TOKEN})
            if resp.status_code != 200:
                globals()["_tg_reset_last_error"] = f"pending-sends HTTP {resp.status_code}"
                log_error(f"tg reset pending-sends HTTP {resp.status_code}")
                return -1
            sends = resp.json().get("sends", [])
            done = []
            blocked = []
            for item in sends:
                try:
                    await application.bot.send_message(
                        chat_id=item["chatId"],
                        text=(f"🔐 ATLAS পাসওয়ার্ড রিসেট কোড: <code>{item['code']}</code>\n"
                              "👆 Click to copy\n\n"
                              "কোডটি ১০ মিনিটের মধ্যে ওয়েবসাইটে বসাও। "
                              "তুমি রিকোয়েস্ট না করলে উপেক্ষা করো, কাউকে কোড দিও না."),
                        parse_mode=ParseMode.HTML)
                    done.append(item["id"])
                except Exception as e:
                    # Do NOT ack a failed send: code stays queued and the
                    # wake retry below tries again (10-min expiry bounds it).
                    globals()["_tg_reset_last_error"] = f"{type(e).__name__}: {e}"[:300]
                    log_error(f"tg reset send failed: {e}")
                    if "blocked" in str(e).lower() or "forbidden" in str(e).lower():
                        # Permanent: user blocked the bot. Ack so it stops
                        # retrying, and tell edge to unlink the chat so the
                        # next reset goes through the Start-button flow
                        # (unblock + Start relinks and code lands in chat).
                        done.append(item["id"])
                        blocked.append(item["chatId"])
            if blocked:
                await client.post(url, json={"action": "delivery-blocked", "botToken": BOT_TOKEN, "chatIds": blocked})
            if done:
                await client.post(url, json={"action": "pending-ack", "botToken": BOT_TOKEN, "ids": done})
            return len(sends) - len(done)
    except Exception as e:
        globals()["_tg_reset_last_error"] = f"{type(e).__name__}: {e}"[:300]
        log_error(f"tg reset wake failed: {e}")
        return -1

async def _tg_reset_wake():
    """Coalesce wakes: at most one pending-sends call per 2s."""
    global _tg_reset_wake_lock, _tg_reset_last_wake
    import time as _time
    if _tg_reset_wake_lock is None:
        _tg_reset_wake_lock = asyncio.Lock()
    async with _tg_reset_wake_lock:
        wait = 2.0 - (_time.monotonic() - _tg_reset_last_wake)
        if wait > 0:
            await asyncio.sleep(wait)
        _tg_reset_last_wake = _time.monotonic()
        # Retry inside this wake only (no polling): covers a transient
        # Telegram/edge failure so a queued code is not left stranded.
        remaining = -1
        for attempt in range(3):
            remaining = await _tg_reset_send_once()
            if remaining == 0:
                break
            await asyncio.sleep(3 * (attempt + 1))
        globals()["_tg_reset_last_remaining"] = remaining
        return remaining

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    user_id = user['user_id']
    first_name = user['first_name']
    log(f"📱 /start from {user_id} ({first_name})")
    (await _db(create_user, user_id, first_name, user['username']))

    # v4.0: Share & Challenge deep link — /start quiz_<id> or /start quiz_<id>_c<sender_id>
    # LMS Telegram link: /start link_<code> from atlascourses.com profile.
    # Bot API cannot message a phone number; linking saves chat_id so
    # password-reset codes can be sent to this chat later.
    if context.args and context.args[0].startswith('link_'):
        link_code = context.args[0][5:].strip()
        ok = False
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(
                    "https://vkucxxghqtlzvnlrlkmh.supabase.co/functions/v1/telegram-password-reset",
                    json={"action": "link-confirm", "code": link_code, "chatId": user_id},
                )
                ok = resp.status_code == 200 and resp.json().get("ok") is True
        except Exception:
            ok = False
        await update.message.reply_text(
            "✅ Telegram link hoye geche! Ekhon password bhule gele atlascourses.com Forgot Password e Telegram Number dile ekhane code ashbe."
            if ok else
            "❌ Link code ta expired ba bhul. Website er Profile theke abar Connect Telegram e click koro."
        )
        return

    # LMS Forgot Password one-click: /start reset_<token> from the Send
    # button. Confirming links this chat and the bot itself replies the
    # 6-digit code here -- no prior Connect Telegram needed.
    if context.args and context.args[0].startswith('reset_'):
        reset_token = context.args[0][6:].strip()
        code = None
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(
                    "https://vkucxxghqtlzvnlrlkmh.supabase.co/functions/v1/telegram-password-reset",
                    json={"action": "reset-confirm", "token": reset_token, "chatId": user_id},
                )
                if resp.status_code == 200 and resp.json().get("ok") is True:
                    code = resp.json().get("code")
        except Exception:
            code = None
        await update.message.reply_text(
            f"🔐 ATLAS পাসওয়ার্ড রিসেট কোড: <code>{code}</code>\n👆 Click to copy\n\nকোডটি ১০ মিনিটের মধ্যে ওয়েবসাইটে বসাও। তুমি রিকোয়েস্ট না করলে উপেক্ষা করো, কাউকে কোড দিও না."
            if code else
            "❌ রিসেট লিংকটি মেয়াদোত্তীর্ণ বা ভুল। ওয়েবসাইটের Forgot Password থেকে Telegram নম্বর দিয়ে আবার Send করো.",
            parse_mode=ParseMode.HTML,
        )
        return

    if context.args and context.args[0].startswith('quiz_'):
        raw = context.args[0][5:]  # remove 'quiz_' prefix
        sender_id = 0
        if '_c' in raw:
            parts = raw.rsplit('_c', 1)
            quiz_id = parts[0].strip()
            try:
                sender_id = int(parts[1])
            except (ValueError, IndexError):
                sender_id = 0
        else:
            quiz_id = raw.strip()
        if sender_id and sender_id != user_id:
            _challenge_map[user_id] = {'quiz_id': quiz_id, 'sender_id': sender_id}
        mcq_data = await get_mcq(quiz_id)
        if mcq_data:
            mcqs = mcq_data['mcqs']
            prompt_name = (await _db(get_prompt_display_name, mcq_data.get('prompt_type', 'prompt_1')))
            challenge_line = ""
            if sender_id and sender_id != user_id:
                try:
                    si = get_supabase().table('users').select('first_name').eq('user_id', sender_id).limit(1).execute()
                    sn = si.data[0]['first_name'] if si.data else "Friend"
                except Exception:
                    sn = "Friend"
                challenge_line = f"\n⚔️ Challenge from: {escape_markdown(sn, version=1)}"
            text = (f"🔥 Quiz Challenge গ্রহণ করো, {first_name}!{challenge_line}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📝 Total MCQ: {len(mcqs)}\n📋 Type: {prompt_name}\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n\n{get_ayat(None)}")
            kb = mcq_set_keyboard(quiz_id, user_id)
            image_file_id = mcq_data.get('image_file_id')
            try:
                if image_file_id:
                    await update.message.reply_photo(photo=image_file_id, caption=text, reply_markup=InlineKeyboardMarkup(kb))
                else:
                    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(kb))
            except Exception:
                await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(kb))
            return
        else:
            await update.message.reply_text("❌ Quiz টি পাওয়া যায়নি বা মেয়াদোত্তীর্ণ।")

    allowed, usage, limit, is_perm = (await _db(check_access, user_id))
    status = "✅ Permitted" if is_perm else "🔒 Free"
    safe_name = escape_markdown(first_name, version=1)

    if is_admin(user_id):
        welcome = f"""🔐 **ADMIN PANEL**
━━━━━━━━━━━━━━━━━━━━━━
👋 Welcome, {safe_name}!

👥 **ইউজার ম্যানেজমেন্ট:**
  /permit `<user_id>` — ইউজার পারমিট (100/day)
  /permit remove `<user_id>` — পারমিট রিমুভ
  /info — ইউজার ইউসেজ রিপোর্ট

⚙️ **সেটিংস:**
  /limit `<count>` — সবার ডেইলি লিমিট
  /limit `<user_id>` `<count>` — নির্দিষ্ট ইউজার লিমিট
  /free `<count>` — ফ্রি লিমিট
  /daily `<count>` — পারমিটেড লিমিট
  /setneg `<value>` — নেগেটিভ মার্ক (-0.50)
  /settimer `<seconds>` — কুইজ টাইমার
  /tag `<text>` — কুইজ ট্যাগ (off দিলে রিমুভ)
  /exp `<text>` — এক্সপ্লানেশন suffix

📝 **প্রম্পট:**
  /prompt — প্রম্পট লিস্ট/এডিট/অ্যাড

📨 **ব্রডকাস্ট:**
  /send — কোনো মেসেজে reply দিয়ে সবাইকে পাঠান

📊 **অন্যান্য:**
  /log — আজকের এরর লগ
  /error — Latest error log (v4.0)
  /class add — ফ্রী ক্লাস অ্যাড
  /help — সব কমান্ডের বিস্তারিত

━━━━━━━━━━━━━━━━━━━━━━
📊 **Today:** {usage}/{limit} | 👥 **Status:** {status}"""
    else:
        welcome = f"""🌟 স্বাগতম {safe_name}..!

🚀 **ATLAS MCQ BOT** এ আপনাকে স্বাগতম!

📸 একটি **Image/PDF** অথবা **Text** পাঠান — আমি সাথে সাথে MCQ বানিয়ে দিবো।

📊 **আজকের ব্যবহার:** {usage}/{limit}
📋 **Status:** {status}

📋 **কমান্ড:**
  /start — বট শুরু
  /all — আপনার সব তৈরি করা MCQ দেখুন
  /timer — 🍅 Pomodoro Study Timer
  /revision — 🔁 আগের MCQ ঝালাই
  /random — 🎲 Random MCQ Practice
  /progress — 📊 নিজের অগ্রগতি দেখুন
  /report — 📈 বিগত দিনের Report
  /gpa — 🎯 MBBS GPA Score হিসাব
  /bmexam — 🔖 Bookmark MCQ দিয়ে Exam
  /class — 🎓 এটলাসের ফ্রী ক্লাস
  /bm — বুকমার্ক করা MCQ এর PDF ডাউনলোড
  /pdfc — 📸 একাধিক Image → PDF বানান
  /help — সাহায্য"""
    from menu_module import _build_reply_keyboard
    menu_kb = await _build_reply_keyboard(0)
    await update.message.reply_text(welcome, parse_mode=ParseMode.MARKDOWN, reply_markup=menu_kb)

# ============================================================
# FEATURE: /pdfc — multi-image → single PDF (ported from QuizBot)
# ============================================================
# PDF features (render + PDF input) are OFF by default — they push RAM past
# the 512MB limit. Set PDF_FEATURES_ENABLED=1 to re-enable.
PDF_FEATURES_ENABLED = os.getenv("PDF_FEATURES_ENABLED", "0") == "1"
PDF_DISABLED_MSG = "\u26a0\ufe0f PDF \u09b8\u09c1\u09ac\u09bf\u09a7\u09be \u09b8\u09be\u09ae\u09df\u09bf\u0995\u09ad\u09be\u09ac\u09c7 \u09ac\u09a8\u09cd\u09a7 \u0986\u099b\u09c7\u0964"


async def _pdf_off(update_or_query) -> None:
    try:
        if hasattr(update_or_query, "answer"):
            await update_or_query.answer(PDF_DISABLED_MSG, show_alert=True)
        else:
            await update_or_query.message.reply_text(PDF_DISABLED_MSG)
    except Exception:
        pass


async def cmd_pdfc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not PDF_FEATURES_ENABLED:
        await _pdf_off(update)
        return
    context.user_data['pdfc_collecting'] = True
    context.user_data['pdfc_imgs'] = []
    await update.message.reply_text(
        "📸 Image collection mode চালু!\n\n"
        "একটার পর একটা image পাঠাও।\n"
        "শেষ হলে /done দাও — ATLAS.pdf বানিয়ে দেব।\n\n"
        "❌ বাতিল করতে /cancel দাও।"
    )

async def cmd_pdfc_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not PDF_FEATURES_ENABLED:
        await _pdf_off(update)
        return
    if not context.user_data.get('pdfc_collecting'):
        await update.message.reply_text("❌ আগে /pdfc দিয়ে image collection শুরু করো!")
        return
    imgs = context.user_data.get('pdfc_imgs', [])
    context.user_data['pdfc_collecting'] = False
    context.user_data.pop('pdfc_imgs', None)
    if not imgs:
        await update.message.reply_text("❌ কোনো image পাওয়া যায়নি!")
        return

    loading = await update.message.reply_text(f"⏳ {len(imgs)} টি image দিয়ে PDF বানানো হচ্ছে...\n📊 Progress: {_progress_bar(0)} 0%")
    try:
        from PIL import Image as PILImage
        import io as _io
        pdf_images = []
        total_imgs = len(imgs)
        last_pct = -1
        for idx, img_bytes in enumerate(imgs):
            im = PILImage.open(_io.BytesIO(img_bytes)).convert("RGB")
            pdf_images.append(im)
            pct = int((idx + 1) / total_imgs * 100)
            if pct != last_pct and (pct % 10 == 0 or idx == total_imgs - 1):
                last_pct = pct
                try:
                    await loading.edit_text(
                        f"⏳ {total_imgs} টি image দিয়ে PDF বানানো হচ্ছে...\n"
                        f"📊 Progress: {_progress_bar(pct)} {pct}%\n"
                        f"✅ প্রসেস হয়েছে: {idx+1}/{total_imgs}"
                    )
                except Exception:
                    pass

        buf = _io.BytesIO()
        pdf_images[0].save(buf, format="PDF", save_all=True, append_images=pdf_images[1:])
        pdf_bytes = buf.getvalue()
        buf2 = BytesIO(pdf_bytes)
        buf2.name = "ATLAS.pdf"

        await update.message.reply_document(
            document=buf2,
            filename="ATLAS.pdf",
            caption=f"📄 ATLAS.pdf — {len(pdf_images)} pages"
        )
        try:
            await loading.delete()
        except Exception:
            pass
    except Exception as e:
        log_error(f"pdfc PDF build error: {e}")
        await loading.edit_text(BUSY_MSG)

async def cmd_pdfc_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data['pdfc_collecting'] = False
    context.user_data.pop('pdfc_imgs', None)
    try:
        from auto_module import request_cancel
        if request_cancel(update.effective_chat.id):
            await update.message.reply_text("🛑 /auto বন্ধ করা হচ্ছে...")
            return
    except Exception:
        pass
    await update.message.reply_text("❌ Image collection বাতিল।")

# ============================================================
# SECTION: /tf — PDF pagewise True/False MCQ (prompt_2 forced)
# Usage: /tf -p 1-5 -c @channel -m "Topic Name" [10]
#        /tf -p 2 -c -100xxx -t 447 -m "Group Topic" [10]
# ============================================================
def _parse_tf_params(text: str) -> dict:
    result = {"page_range": None, "channel_id": None, "topic": None,
              "thread_id": None, "mcq_count": None}
    m = re.search(r'-p\s+([\d,\-]+)', text)
    if m:
        result["page_range"] = m.group(1)
    m = re.search(r'-c\s+(@\S+|-100\d+)', text)
    if m:
        result["channel_id"] = m.group(1)
    m = (re.search(r'-m\s+"([^"]+)"', text) or re.search(r"-m\s+'([^']+)'", text)
         or re.search(r'-m\s+(\S+)', text))
    if m:
        result["topic"] = m.group(1)
    m = re.search(r'-t\s+"?(\d+)"?', text)
    if m:
        result["thread_id"] = int(m.group(1))
    m_bracket = re.search(r'\[(\d+)\]', text)
    if m_bracket:
        result["mcq_count"] = int(m_bracket.group(1))
    return result

def _expand_page_range(page_range: Optional[str], total_pages: int) -> List[int]:
    """'1-5' / '2' / '1,3,5' / '1-3,7' → sorted 1-indexed page numbers, clamped."""
    if not page_range:
        return list(range(1, total_pages + 1))
    pages = set()
    for part in page_range.split(','):
        part = part.strip()
        if not part:
            continue
        if '-' in part:
            a, b = part.split('-', 1)
            try:
                a, b = int(a), int(b)
            except ValueError:
                continue
            lo, hi = min(a, b), max(a, b)
            for p in range(lo, hi + 1):
                if 1 <= p <= total_pages:
                    pages.add(p)
        else:
            try:
                p = int(part)
                if 1 <= p <= total_pages:
                    pages.add(p)
            except ValueError:
                continue
    return sorted(pages) if pages else list(range(1, total_pages + 1))

async def cmd_tf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/tf — reply to a PDF to generate True/False (সত্য-মিথ্যা) style MCQs
    page-by-page, optionally posting each page's set to a channel/group/thread."""
    await update.message.reply_text(AI_OFF_MSG)
    return
    if not PDF_FEATURES_ENABLED:
        await _pdf_off(update)
        return
    user = get_user_info(update)
    user_id = user['user_id']
    msg = update.message
    reply = msg.reply_to_message

    if not reply or not (reply.document and (reply.document.mime_type or '').startswith('application/pdf')):
        await msg.reply_text(
            "❌ PDF ফাইলে reply করে /tf দাও!\n\n"
            "<b>Format:</b>\n"
            "<code>/tf -p 1-5 -c @channel -m \"Topic Name\" [10]</code>\n"
            "<code>/tf -p 2 -c -100xxx -t 447 -m \"Group Topic\" [10]</code>\n\n"
            "📌 -p = page range (না দিলে সব page)\n"
            "📌 -c = channel/group id (না দিলে এই চ্যাটেই পাঠাবে)\n"
            "📌 -m = topic name\n"
            "📌 -t = group topic/thread id (শুধু -c এ group id দিলে)\n"
            "📌 [N] = প্রতি পেইজে কতগুলো MCQ (ঐচ্ছিক)",
            parse_mode=ParseMode.HTML
        )
        return

    allowed, usage, limit, is_perm = (await _db(check_access, user_id))
    if not allowed:
        if is_perm:
            await msg.reply_text(f"❌ আপনার আজকের লিমিট ({limit}) শেষ। আগামীকাল আবার চেষ্টা করুন।")
        else:
            await msg.reply_text(PREMIUM_MSG)
        return

    text = msg.text or ""
    params = _parse_tf_params(text)
    topic = params["topic"] or "✅ সত্য-মিথ্যার প্রশ্ন"
    target_chat_id = params["channel_id"] or msg.chat_id
    thread_id = params["thread_id"]
    per_page_count = params["mcq_count"]

    document = reply.document
    if document.file_size and document.file_size > TELEGRAM_MAX_FILE_SIZE:
        await msg.reply_text("❌ PDF সাইজ 20MB-এর বেশি — ডাউনলোড সম্ভব না।")
        return

    status = await msg.reply_text("⏳ PDF ডাউনলোড হচ্ছে...")
    try:
        file = await context.bot.get_file(document.file_id)
        pdf_bytes = bytes(await file.download_as_bytearray())
    except Exception as e:
        log_error(f"/tf PDF download error: {e}")
        await status.edit_text("❌ PDF ডাউনলোড করতে সমস্যা হয়েছে।")
        return

    # v4.1: RAM-safety fix — get page COUNT cheaply (pypdf, no rendering),
    # then render only the requested pages ONE AT A TIME later in the loop.
    # Rendering the whole PDF up front (convert_from_bytes with no page
    # limit) loaded every page into memory simultaneously, which blew past
    # the 512MB container limit on larger PDFs. Now peak memory is capped
    # to roughly one rendered page at a time.
    try:
        from pypdf import PdfReader
        total_pages = len(PdfReader(BytesIO(pdf_bytes)).pages)
    except Exception as e:
        log_error(f"/tf PDF page-count error: {e}")
        await status.edit_text(BUSY_MSG)
        return

    if total_pages == 0:
        await status.edit_text("❌ PDF-এ কোনো page পাওয়া যায়নি।")
        return

    page_numbers = _expand_page_range(params["page_range"], total_pages)
    if not page_numbers:
        await status.edit_text("❌ দেওয়া page range অনুযায়ী কোনো valid page পাওয়া যায়নি।")
        return

    await status.edit_text(f"✅ {total_pages} page-এর PDF। {len(page_numbers)} page প্রসেস হবে...\n🎯 Topic: {topic}")

    from pdf2image import convert_from_bytes
    import time as _time

    ok_count = 0
    fail_count = 0
    all_mcqs_for_csv = []  # collect every page's MCQs to build one final CSV
    page_stats = []  # (page_no, mcq_count_or_None, seconds_taken) — live dashboard rows
    overall_start = _time.monotonic()

    def _fmt_secs(s: float) -> str:
        return f"{s:.1f}s" if s < 60 else f"{int(s // 60)}m {s % 60:.0f}s"

    def _build_dashboard() -> str:
        elapsed = _time.monotonic() - overall_start
        lines = [f"⏳ Processing... ({len(page_stats)}/{len(page_numbers)} page)",
                  f"⏱️ Elapsed: {_fmt_secs(elapsed)}", "",
                  "📄 Page | MCQ | Time"]
        for p_no, m_count, secs in page_stats[-15:]:  # keep message short — last 15 rows
            status_icon = "✅" if m_count is not None else "❌"
            mcq_str = str(m_count) if m_count is not None else "fail"
            lines.append(f"{status_icon} {p_no} | {mcq_str} | {_fmt_secs(secs)}")
        if len(page_stats) > 15:
            lines.insert(3, f"... ({len(page_stats) - 15} আগের row লুকানো)")
        return "\n".join(lines)

    _last_update = [0.0]

    for idx, page_no in enumerate(page_numbers, 1):
        page_start = _time.monotonic()
        try:
            now = _time.monotonic()
            if now - _last_update[0] >= 1.2 or idx == 1:
                await status.edit_text(_build_dashboard())
                _last_update[0] = now
        except Exception:
            pass
        try:
            # Render ONLY this single page, then discard it before moving on
            # — keeps peak memory to ~one page's worth of pixels regardless
            # of total PDF size.
            rendered = await asyncio.to_thread(
                convert_from_bytes, pdf_bytes, dpi=150,
                first_page=page_no, last_page=page_no
            )
            if not rendered:
                fail_count += 1
                page_stats.append((page_no, None, _time.monotonic() - page_start))
                log_error(f"/tf page {page_no} render returned empty")
                continue
            page_img = rendered[0]

            img_buf = BytesIO()
            page_img.convert("RGB").save(img_buf, format="JPEG", quality=90)
            image_bytes = img_buf.getvalue()
            del rendered, page_img, img_buf

            mcqs, error = await generate_mcq_from_image(image_bytes, 'prompt_2')
            if error or not mcqs:
                fail_count += 1
                page_stats.append((page_no, None, _time.monotonic() - page_start))
                log_error(f"/tf page {page_no} failed: {error}")
                continue

            if per_page_count and per_page_count > 0:
                mcqs = mcqs[:per_page_count]

            mcqs = (await _db(apply_tag_exp, clean_mcq_options(mcqs)))
            all_mcqs_for_csv.extend(mcqs)
            (await _db(increment_usage, user_id))
            ok_count += 1
            page_stats.append((page_no, len(mcqs), _time.monotonic() - page_start))
        except Exception as e:
            fail_count += 1
            page_stats.append((page_no, None, _time.monotonic() - page_start))
            log_error(f"/tf page {page_no} error: {e}")

    total_elapsed = _time.monotonic() - overall_start
    try:
        await status.edit_text(
            f"🏁 সম্পন্ন! ✅ {ok_count} page সফল"
            + (f", ❌ {fail_count} page ব্যর্থ" if fail_count else "")
            + f"\n⏱️ মোট সময়: {_fmt_secs(total_elapsed)}"
            + f"\n📝 মোট MCQ: {len(all_mcqs_for_csv)}"
        )
    except Exception:
        pass

    # v4.1: final CSV export — QuizBot's exact CSV format
    # (questions,option1,option2,option3,option4,answer,explanation;
    # answer = 1/2/3/4 for A/B/C/D).
    if all_mcqs_for_csv:
        try:
            csv_buf = StringIO()
            writer = csv.writer(csv_buf)
            writer.writerow(["questions", "option1", "option2", "option3", "option4", "answer", "explanation"])
            ans_map = {0: "1", 1: "2", 2: "3", 3: "4", "A": "1", "B": "2", "C": "3", "D": "4"}
            for m in all_mcqs_for_csv:
                opts = (m.get('options', []) + ["", "", "", ""])[:4]
                ans = m.get('answer', 0)
                if isinstance(ans, str):
                    ans_val = ans_map.get(ans.strip().upper(), "1")
                else:
                    try:
                        ans_val = ans_map.get(int(ans), "1")
                    except (TypeError, ValueError):
                        ans_val = "1"
                writer.writerow([
                    m.get('question', ''), opts[0], opts[1], opts[2], opts[3],
                    ans_val, m.get('explanation', '')
                ])
            csv_bytes = csv_buf.getvalue().encode('utf-8-sig')
            csv_file = BytesIO(csv_bytes)
            csv_file.name = f"tf_{topic[:30]}.csv"
            send_doc_kwargs = {
                "chat_id": target_chat_id, "document": csv_file,
                "filename": csv_file.name,
                "caption": f"📄 {topic}\n📝 মোট MCQ: {len(all_mcqs_for_csv)} ({ok_count} page)"
            }
            if thread_id:
                send_doc_kwargs["message_thread_id"] = thread_id
            try:
                await context.bot.send_document(**send_doc_kwargs)
            except BadRequest as bre:
                if thread_id and "thread" in str(bre).lower():
                    send_doc_kwargs.pop("message_thread_id", None)
                    await context.bot.send_document(**send_doc_kwargs)
                else:
                    raise
        except Exception as e:
            log_error(f"/tf CSV export error: {e}")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    user_id = user['user_id']
    if not is_admin(user_id):
        help_text = (
            "📋 <b>সাহায্য</b>\n\n"
            "👥 <b>ইউজার কমান্ড:</b>\n"
            "  /start — বট শুরু, স্বাগতম মেসেজ\n"
            "  /all — আপনার সব তৈরি করা MCQ সেট দেখুন\n"
            "  /timer — 🍅 Pomodoro Study Timer\n"
            "  /revision — 🔁 All/Mistake/Special MCQ ঝালাই\n"
            "  /random — 🎲 সব MCQ থেকে Random Practice\n"
            "  /progress — 📊 Progress Chart + Analysis\n"
            "  /report — 📈 ৩/৭/১৫/৩০ দিনের Report\n"
            "  /gpa — 🎯 SSC+HSC GPA দিয়ে MBBS Score\n"
            "  /bmexam — 🔖 Bookmark করা MCQ দিয়ে Exam\n"
            "  /class — 🎓 এটলাসের ফ্রী ক্লাস (YouTube)\n"
            "  /bm — বুকমার্ক করা MCQ এর PDF ডাউনলোড\n\n"
            "📸 <b>কিভাবে MCQ বানাবেন:</b>\n"
            "  1. একটি Image/PDF পাঠান\n"
            "  2. MCQ টাইপ সিলেক্ট করুন (৪ ধরনের)\n"
            "  3. MCQ রেডি! Poll/Quiz/Web Exam দিন\n"
            "  4. 🧠 জ্ঞানমূলক / 💡 অনুধাবনমূলক PDF ও নিতে পারবেন!\n\n"
            "📝 <b>MCQ টাইপ:</b>\n"
            "  🩺 Medical Standard — সাধারণ মেডিকেল MCQ\n"
            "  ✅ সত্য-মিথ্যা — True/False স্টাইল\n"
            "  🔥 কঠিন প্রশ্ন — অ্যাডভান্সড লেভেল\n"
            "  🎲 Mixed — সবগুলো মিলিয়ে\n\n"
            "❓ <b>কোনো সমস্যা?</b> এডমিনের সাথে যোগাযোগ করুন।\n"
            "🔗 Owner: @rafi_somc"
        )
        await update.message.reply_text(help_text, parse_mode=ParseMode.HTML)
        return
    help_text = (
        "📋 <b>ALL COMMANDS — ADMIN</b>\n\n"
        "👥 <b>ইউজার কমান্ড:</b>\n"
        "  /start, /all, /bm, /bmexam, /gpa, /timer, /revision, /random, /progress, /report, /class, /help\n\n"
        "👨‍💼 <b>এডমিন কমান্ড:</b>\n"
        "  /permit &lt;id&gt; — পারমিট (50/day)\n"
        "  /permit remove &lt;id&gt; — পারমিট রিমুভ\n"
        "  /info — ইউজার রিপোর্ট\n"
        "  /limit &lt;count&gt; — সবার ডেইলি লিমিট\n"
        "  /limit &lt;id&gt; &lt;count&gt; — নির্দিষ্ট ইউজার\n"
        "  /free &lt;count&gt; — ফ্রি লিমিট\n"
        "  /daily &lt;count&gt; — পারমিটেড লিমিট\n"
        "  /setneg &lt;value&gt; — নেগেটিভ মার্ক\n"
        "  /settimer &lt;sec&gt; — টাইমার\n"
        "  /tag &lt;text&gt; — ট্যাগ (off=রিমুভ)\n"
        "  /exp &lt;text&gt; — exp suffix (off=রিমুভ)\n"
        "  /prompt — প্রম্পট ম্যানেজমেন্ট\n"
        "  /send — ব্রডকাস্ট\n"
        "  /log — এরর লগ\n"
        "  /error — Latest error log\n"
        "  /class add — ক্লাস অ্যাড\n"
        "  /ping — Bot Status Dashboard\n"
        "  /live — CSV থেকে Live Quiz"
    )
    await update.message.reply_text(help_text, parse_mode=ParseMode.HTML)

async def cmd_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    user_id = user['user_id']
    log(f"📚 /all from {user_id}")
    mcqs_data = (await _db(get_user_mcqs, user_id))
    if not mcqs_data:
        await update.message.reply_text("📭 আপনার কোনো সংরক্ষিত MCQ নেই।\n\nএকটি Image বা Text পাঠিয়ে MCQ বানান!")
        return
    await update.message.reply_text(f"📚 আপনার মোট **{len(mcqs_data)}** টি MCQ সেট আছে। লোড হচ্ছে...", parse_mode=ParseMode.MARKDOWN)
    for i, mcq_data in enumerate(mcqs_data):
        try:
            mcqs = mcq_data['mcqs']
            quiz_id = mcq_data['quiz_id']
            prompt_type = mcq_data.get('prompt_type', 'prompt_1')
            count = len(mcqs)
            created = mcq_data.get('created_at', 'Unknown')
            prompt_name = (await _db(get_prompt_display_name, prompt_type))
            # v4.0: date + time both shown
            created_str = f"{created[:10]} 🕐 {created[11:16]}" if created and len(str(created)) >= 16 else (created[:10] if created else 'Unknown')
            text = f"📦 MCQ Set #{i+1}\n📝 {count} টি প্রশ্ন\n📋 Type: {prompt_name}\n🔄 Source: {mcq_data.get('source_type','text')}\n📅 {created_str}"
            keyboard = [
                [InlineKeyboardButton("📊 Poll Solve", callback_data=f"poll_{quiz_id}"), InlineKeyboardButton("📝 Quiz Solve", callback_data=f"quiz_{quiz_id}")],
                [InlineKeyboardButton("🌐 Website Exam", url=f"{RENDER_URL}/exam/{quiz_id}?uid={user_id}")],
                [InlineKeyboardButton("🗑️ Delete", callback_data=f"del_{quiz_id}"), share_button(quiz_id, user_id)],
            ]
            image_file_id = mcq_data.get('image_file_id')
            if image_file_id:
                try:
                    await update.message.reply_photo(photo=image_file_id, caption=text, reply_markup=InlineKeyboardMarkup(keyboard))
                except Exception:
                    await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard))
            else:
                await update.message.reply_text(text, reply_markup=InlineKeyboardMarkup(keyboard))
            await asyncio.sleep(0.5)
        except Exception as e:
            log_error(f"Error showing MCQ set {i}: {e}")
            continue

async def cmd_bm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not PDF_FEATURES_ENABLED:
        await _pdf_off(update)
        return
    user = get_user_info(update)
    user_id = user['user_id']
    log(f"📑 /bm from {user_id}")
    bms = (await _db(get_all_bookmarks, user_id))
    if not bms:
        await update.message.reply_text(
            "📭 আপনার কোনো Bookmark করা MCQ নেই।\n\n🌐 Website Exam এ গিয়ে 🔖 বাটনে চাপ দিয়ে প্রশ্ন Bookmark করুন!\n\n💡 Bookmark MCQ দিয়ে Exam দিতে: /bmexam"
        )
        return
    wait_msg = await update.message.reply_text(f"🔖 Bookmark PDF তৈরি হচ্ছে...\n📦 মোট {len(bms)} টি Bookmark MCQ")
    async def _edit_bm(t):
        try:
            await wait_msg.edit_text(t)
        except Exception:
            pass
    bm_prog = asyncio.create_task(live_progress_task(_edit_bm, "Bookmark", total_eta=15, verb="PDF তৈরি হচ্ছে"))
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.post(
                f"{PUBLIC_BASE_URL}/api/bookmark-pdf",
                json={"mcqs": bms, "header_label": "ATLAS Bookmark Practice Sheet"}
            )
            ct = resp.headers.get("content-type", "")
            if resp.status_code == 200 and "pdf" in ct:
                pdf_bytes = resp.content
            else:
                try:
                    j = resp.json()
                    reason = j.get("message") or f"status {resp.status_code}"
                except Exception:
                    reason = f"status {resp.status_code}"
                raise Exception(f"Bookmark PDF API failed: {reason}")
        bm_prog.cancel()
        pdf_file = BytesIO(pdf_bytes)
        pdf_file.name = f"ATLAS_Bookmark_Sheet.pdf"
        await update.message.chat.send_document(
            document=pdf_file,
            caption=f"🔖 **ATLAS Bookmark Practice Sheet**\n📦 মোট {len(bms)} টি Bookmark MCQ\n🚀 সেরা গাইডলাইনে গোছানো প্রস্তুতি - এটলাস",
            parse_mode=ParseMode.MARKDOWN
        )
        try:
            await wait_msg.delete()
        except Exception:
            pass
    except Exception as e:
        log_error(f"Bookmark PDF error: {e}")
        try:
            bm_prog.cancel()
        except Exception:
            pass
        try:
            await wait_msg.edit_text(f"❌ Bookmark PDF তৈরি করা যায়নি\n📋 কারণ: {str(e)[:200]}")
        except Exception:
            pass

# ── v4.0: /bmexam ──
async def cmd_bmexam(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not PDF_FEATURES_ENABLED:
        await _pdf_off(update)
        return
    user = get_user_info(update)
    user_id = user['user_id']
    log(f"🔖 /bmexam from {user_id}")
    bms = (await _db(get_all_bookmarks, user_id))
    if not bms:
        await update.message.reply_text("📭 আপনার কোনো Bookmark করা MCQ নেই।\n\n🌐 Website Exam এ গিয়ে 🔖 বাটনে চাপ দিয়ে প্রশ্ন Bookmark করুন!")
        return
    _pending_input[user_id] = {'type': 'bmexam_count'}
    await update.message.reply_text(
        f"🔖 **Bookmark Exam!**\n━━━━━━━━━━━━━━━━━━━━━━\n📦 আপনার মোট Bookmark করা MCQ: **{len(bms)}** টি\n\nকয়টা প্রশ্নে Exam দিতে চান?\nসংখ্যা লিখুন (যেমন: 5/10) অথবা সব প্রশ্নে দিতে \"All\" লিখুন",
        parse_mode=ParseMode.MARKDOWN
    )

# ── v4.0: /gpa ──
async def cmd_gpa(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    log(f"🎯 /gpa from {user['user_id']}")
    _pending_input[user['user_id']] = {'type': 'gpa_ssc'}
    await update.message.reply_text("🎯 **MBBS GPA Score Calculator**\n━━━━━━━━━━━━━━━━━━━━━━\n\n১) আপনার SSC GPA কত? (যেমন: 5.00)", parse_mode=ParseMode.MARKDOWN)

# ── v4.0: /error (admin) ──
async def cmd_error(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    error_file = os.path.join(LOG_DIR, f"errors_{datetime.now(BD_TZ).strftime('%Y-%m-%d')}.log")
    try:
        if os.path.exists(error_file):
            with open(error_file, "r", encoding="utf-8") as f:
                content = f.read()
            if content.strip():
                tail = content[-3800:]
                await update.message.reply_text(f"🚨 Latest Errors:\n\n{tail}")
            else:
                await update.message.reply_text("✅ আজ কোনো error নেই!")
        else:
            await update.message.reply_text("✅ আজ কোনো error নেই!")
    except Exception as e:
        await update.message.reply_text(f"❌ Log read error: {e}")

async def cmd_info(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    try:
        client = get_supabase()
        all_rows = client.table('users').select('user_id,first_name,is_permitted,usage_count,daily_limit,practice_count').order('practice_count', desc=True).execute().data or []
    except Exception as e:
        log_error(f"/info query error: {e}")
        all_rows = []
    if not all_rows:
        await update.message.reply_text("📊 কোনো ইউজার ডাটা নেই।")
        return
    paid = sorted([r for r in all_rows if r.get('is_permitted')], key=lambda r: r.get('practice_count', 0), reverse=True)
    free = sorted([r for r in all_rows if not r.get('is_permitted')], key=lambda r: r.get('practice_count', 0), reverse=True)
    header = (
        f"📊 <b>USER USAGE REPORT</b>\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Total Users:</b> {len(all_rows)}\n"
        f"🌟 <b>Permitted:</b> {len(paid)}\n"
        f"🔒 <b>Free:</b> {len(free)}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
    )
    permitted_text = "🌟 <b>PERMITTED USERS:</b>\n"
    if not paid:
        permitted_text += "  কোনো permitted ইউজার নেই।\n"
    for i, r in enumerate(paid, 1):
        permitted_text += f"{i}. {r.get('first_name','?')} (<code>{r.get('user_id')}</code>) — 📚 {r.get('practice_count',0)} | Today {r.get('usage_count',0)}/{r.get('daily_limit',0)}\n"
    free_text = "\n🔒 <b>FREE USERS:</b>\n"
    if not free:
        free_text += "  কোনো free ইউজার নেই।\n"
    for i, r in enumerate(free, 1):
        free_text += f"{i}. {r.get('first_name','?')} (<code>{r.get('user_id')}</code>) — 📚 {r.get('practice_count',0)} | Today {r.get('usage_count',0)}/{r.get('daily_limit',0)}\n"
    full_text = header + permitted_text + free_text
    if len(full_text) <= 4000:
        await update.message.reply_text(full_text, parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(header + permitted_text[:3800], parse_mode=ParseMode.HTML)
        if free_text.strip():
            await update.message.reply_text(free_text[:4000], parse_mode=ParseMode.HTML)

async def cmd_permit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        await update.message.reply_text("Usage:\n`/permit <user_id>` — পারমিট\n`/permit remove <user_id>` — রিমুভ", parse_mode=ParseMode.MARKDOWN)
        return
    try:
        if args[0].lower() == 'remove' and len(args) > 1:
            target_id = int(args[1])
            (await _db(unpermit_user, target_id))
            await update.message.reply_text(f"❌ User {target_id} permit removed.")
            log(f"🔒 Permit removed: {target_id}")
        else:
            target_id = int(args[0])
            existing = (await _db(get_user, target_id))
            if not existing:
                (await _db(create_user, target_id, f"User_{target_id}", ""))
            (await _db(permit_user, target_id))
            await update.message.reply_text(f"✅ User {target_id} permitted!\n📦 Premium Access: 50 pages/day\n🔄 Reset: প্রতি ২৪ ঘণ্টায়")
            log(f"🔓 Permit granted: {target_id} (50/day premium)")
    except ValueError:
        await update.message.reply_text("❌ সঠিক User ID দিন। যেমন: /permit 123456789")

async def cmd_limit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        await update.message.reply_text("Usage:\n`/limit <count>` — সবার\n`/limit <user_id> <count>` — নির্দিষ্ট ইউজার", parse_mode=ParseMode.MARKDOWN)
        return
    if len(args) == 1:
        count = int(args[0])
        (await _db(set_setting, 'daily_limit', count))
        await update.message.reply_text(f"✅ সবার daily limit **{count}** সেট করা হয়েছে।", parse_mode=ParseMode.MARKDOWN)
    elif len(args) == 2:
        target_id = int(args[0])
        count = int(args[1])
        (await _db(set_user_limit, target_id, count))
        await update.message.reply_text(f"✅ User `{target_id}` এর limit **{count}** সেট করা হয়েছে।", parse_mode=ParseMode.MARKDOWN)

async def cmd_free(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        current = (await _db(get_setting, 'free_limit', DEFAULT_FREE_LIMIT))
        await update.message.reply_text(f"বর্তমান free limit: **{current}**\nUsage: `/free <count>`", parse_mode=ParseMode.MARKDOWN)
        return
    count = int(args[0])
    (await _db(set_setting, 'free_limit', count))
    await update.message.reply_text(f"✅ Free users **{count}** বার use করতে পারবে।", parse_mode=ParseMode.MARKDOWN)

async def cmd_daily(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        current = (await _db(get_setting, 'daily_limit', DEFAULT_DAILY_LIMIT))
        await update.message.reply_text(f"বর্তমান permitted daily limit: **{current}**\nUsage: `/daily <count>`", parse_mode=ParseMode.MARKDOWN)
        return
    count = int(args[0])
    (await _db(set_setting, 'daily_limit', count))
    await update.message.reply_text(f"✅ Permitted users দৈনিক **{count}** বার use করতে পারবে।", parse_mode=ParseMode.MARKDOWN)

async def cmd_setneg(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        current = (await _db(get_setting, 'negative_mark', DEFAULT_NEGATIVE_MARK))
        await update.message.reply_text(f"বর্তমান negative mark: **{current}**\nUsage: `/setneg -0.50`", parse_mode=ParseMode.MARKDOWN)
        return
    value = float(args[0])
    (await _db(set_setting, 'negative_mark', value))
    await update.message.reply_text(f"✅ Negative mark **{value}** সেট করা হয়েছে।", parse_mode=ParseMode.MARKDOWN)

async def cmd_settimer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        current = (await _db(get_setting, 'timer_seconds', DEFAULT_TIMER))
        await update.message.reply_text(f"বর্তমান timer: **{current}** সেকেন্ড\nUsage: `/settimer 30`", parse_mode=ParseMode.MARKDOWN)
        return
    seconds = int(args[0])
    (await _db(set_setting, 'timer_seconds', seconds))
    await update.message.reply_text(f"✅ Quiz timer **{seconds}** সেকেন্ড সেট করা হয়েছে।", parse_mode=ParseMode.MARKDOWN)

async def cmd_tag(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        current = (await _db(get_setting, 'quiz_tag', ''))
        if current:
            await update.message.reply_text(f"📌 Current tag: **[{current}]**\n\nRemove করতে: `/tag off`", parse_mode=ParseMode.MARKDOWN)
        else:
            await update.message.reply_text("📌 কোনো tag সেট নেই।\nUsage: `/tag ExamName`", parse_mode=ParseMode.MARKDOWN)
        return
    if args[0].lower() == 'off':
        (await _db(set_setting, 'quiz_tag', ''))
        await update.message.reply_text("✅ Tag remove করা হয়েছে।")
    else:
        tag = ' '.join(args)
        (await _db(set_setting, 'quiz_tag', tag))
        await update.message.reply_text(f"✅ Tag সেট: **[{tag}]**\n\nসব Quiz/Poll/Exam এ দেখাবে।", parse_mode=ParseMode.MARKDOWN)

async def cmd_exp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    args = context.args
    if not args:
        current = (await _db(get_setting, 'quiz_exp', ''))
        if current:
            await update.message.reply_text(f"📝 Current exp: **{current}**\n\nRemove করতে: `/exp off`", parse_mode=ParseMode.MARKDOWN)
        else:
            await update.message.reply_text("📝 কোনো exp text সেট নেই।\nUsage: `/exp ExamName`", parse_mode=ParseMode.MARKDOWN)
        return
    if args[0].lower() == 'off':
        (await _db(set_setting, 'quiz_exp', ''))
        await update.message.reply_text("✅ Exp text remove করা হয়েছে।")
    else:
        exp_text = ' '.join(args)
        (await _db(set_setting, 'quiz_exp', exp_text))
        await update.message.reply_text(f"✅ Exp text সেট: **{exp_text}**", parse_mode=ParseMode.MARKDOWN)

async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    error_file = os.path.join(LOG_DIR, f"errors_{datetime.now(BD_TZ).strftime('%Y-%m-%d')}.log")
    try:
        if os.path.exists(error_file):
            with open(error_file, "r", encoding="utf-8") as f:
                lines = f.readlines()
            if lines:
                text = "📋 **Recent Errors:**\n\n" + "".join(lines[-15:])
                if len(text) > 4000:
                    text = text[-4000:]
                await update.message.reply_text(text)
            else:
                await update.message.reply_text("✅ আজ কোনো error নেই!")
        else:
            await update.message.reply_text("✅ আজ কোনো error নেই!")
    except Exception as e:
        await update.message.reply_text(f"❌ Log read error: {e}")

async def cmd_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    prompts = (await _db(get_prompts_from_db))
    keyboard = []
    for key, prompt_data in prompts.items():
        name = prompt_data.get('name', key)
        keyboard.append([
            InlineKeyboardButton(f"📝 {name}", callback_data=f"editprompt_{key}"),
            InlineKeyboardButton("👁️ View", callback_data=f"viewprompt_{key}")
        ])
    keyboard.append([InlineKeyboardButton("➕ Add New Prompt", callback_data="addprompt")])
    await update.message.reply_text(
        "⚙️ **PROMPT MANAGEMENT**\n━━━━━━━━━━━━━━━━━━━━━━\n\nবর্তমান প্রম্পটসমূহ। এডিট/ভিউ করতে বাটনে ক্লিক করুন।",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

async def cmd_send(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    replied_msg = update.message.reply_to_message
    if not replied_msg:
        await update.message.reply_text("📨 **Broadcast Usage:**\n\n1. একটি মেসেজ/ইমিজ পাঠান\n2. সেই মেসেজে reply দিয়ে `/send` দিন\n3. সবার কাছে মেসেজটি পাঠানো হবে", parse_mode=ParseMode.MARKDOWN)
        return
    users = (await _db(get_all_users))
    if not users:
        await update.message.reply_text("❌ কোনো ইউজার নেই।")
        return
    keyboard = [[InlineKeyboardButton("✅ হ্যাঁ, পাঠান", callback_data="confirm_send"), InlineKeyboardButton("❌ বাতিল", callback_data="cancel_send")]]
    context.user_data['broadcast_msg'] = replied_msg
    context.user_data['broadcast_users'] = users
    await update.message.reply_text(
        f"📨 **Broadcast Confirm**\n\nসবার কাছে মেসেজ পাঠানো হবে।\n👥 Total Users: **{len(users)}**\n\nContinue?",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

# ============================================================
# SECTION 14: MESSAGE HANDLERS
# ============================================================

TELEGRAM_MAX_FILE_SIZE = 20 * 1024 * 1024  # 20MB — Bot API getFile hard limit

async def handle_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    user_id = user['user_id']

    # v4.1: /pdfc image-collection mode check (ported from QuizBot)
    if context.user_data.get('pdfc_collecting'):
        try:
            if update.message.photo:
                photo = update.message.photo[-1]
                if photo.file_size and photo.file_size > TELEGRAM_MAX_FILE_SIZE:
                    await update.message.reply_text(
                        "❌ Image সাইজ 20MB-এর বেশি — Telegram এর নিজস্ব লিমিটের কারণে "
                        "বট এই ফাইল ডাউনলোড করতে পারবে না। ছবিটা compress/resize করে আবার পাঠান।"
                    )
                    return
                try:
                    file = await context.bot.get_file(photo.file_id)
                except BadRequest as bre:
                    if "too big" in str(bre).lower():
                        await update.message.reply_text(
                            "❌ Image সাইজ 20MB-এর বেশি — Telegram API লিমিটের কারণে "
                            "ডাউনলোড সম্ভব না। ছোট সাইজে আবার পাঠান।"
                        )
                        return
                    raise
                image_bytes = _ingest_shrink(bytes(await file.download_as_bytearray()))
            elif update.message.document and (update.message.document.mime_type or "").startswith("image"):
                doc = update.message.document
                if doc.file_size and doc.file_size > TELEGRAM_MAX_FILE_SIZE:
                    await update.message.reply_text(
                        "❌ Image সাইজ 20MB-এর বেশি — Telegram এর নিজস্ব লিমিটের কারণে "
                        "বট এই ফাইল ডাউনলোড করতে পারবে না। ছবিটা compress/resize করে আবার পাঠান।"
                    )
                    return
                try:
                    file = await context.bot.get_file(doc.file_id)
                except BadRequest as bre:
                    if "too big" in str(bre).lower():
                        await update.message.reply_text(
                            "❌ Image সাইজ 20MB-এর বেশি — Telegram API লিমিটের কারণে "
                            "ডাউনলোড সম্ভব না। ছোট সাইজে আবার পাঠান।"
                        )
                        return
                    raise
                image_bytes = _ingest_shrink(bytes(await file.download_as_bytearray()))
            else:
                await update.message.reply_text("❌ দয়া করে একটি Image পাঠান (PDF collection mode চালু আছে)।")
                return
            context.user_data.setdefault('pdfc_imgs', []).append(image_bytes)
            count = len(context.user_data['pdfc_imgs'])
            await update.message.reply_text(f"✅ Image {count} save হয়েছে! (আরো দাও বা /done)")
        except Exception as e:
            log_error(f"pdfc image save error: {e}")
            await update.message.reply_text(BUSY_MSG)
        return

    log(f"🖼️ Image from {user_id} ({user['first_name']})")
    allowed, usage, limit, is_perm = (await _db(check_access, user_id))
    if not allowed:
        if is_perm:
            await update.message.reply_text(f"❌ আপনার আজকের লিমিট ({limit}) শেষ। আগামীকাল আবার চেষ্টা করুন।")
        else:
            await update.message.reply_text(PREMIUM_MSG)
        return
    try:
        # v4.0: INSTANT acknowledgment (sub-second perceived response)
        instant_msg = await update.message.reply_text("⚡ Image পেয়েছি! প্রসেস হচ্ছে...")
        if update.message.photo:
            photo = update.message.photo[-1]
            if photo.file_size and photo.file_size > TELEGRAM_MAX_FILE_SIZE:
                await instant_msg.edit_text(
                    "❌ Image সাইজ 20MB-এর বেশি — Telegram এর নিজস্ব লিমিটের কারণে "
                    "বট এই ফাইল ডাউনলোড করতে পারবে না। ছবিটা compress/resize করে আবার পাঠান।"
                )
                return
            try:
                file = await context.bot.get_file(photo.file_id)
            except BadRequest as bre:
                if "too big" in str(bre).lower():
                    await instant_msg.edit_text(
                        "❌ Image সাইজ 20MB-এর বেশি — Telegram API লিমিটের কারণে "
                        "ডাউনলোড সম্ভব না। ছোট সাইজে আবার পাঠান।"
                    )
                    return
                raise
            image_bytes = bytes(await file.download_as_bytearray())
            file_id = photo.file_id
            file_unique_id = photo.file_unique_id
        elif update.message.document:
            document = update.message.document
            if document.file_size and document.file_size > TELEGRAM_MAX_FILE_SIZE:
                await instant_msg.edit_text(
                    "❌ File সাইজ 20MB-এর বেশি — Telegram এর নিজস্ব লিমিটের কারণে "
                    "বট এই ফাইল ডাউনলোড করতে পারবে না। ছোট সাইজে আবার পাঠান।"
                )
                return
            if (document.mime_type or "").startswith("application/pdf") and not PDF_FEATURES_ENABLED:
                try:
                    await instant_msg.edit_text(PDF_DISABLED_MSG)
                except Exception:
                    pass
                return
            try:
                file = await context.bot.get_file(document.file_id)
            except BadRequest as bre:
                if "too big" in str(bre).lower():
                    await instant_msg.edit_text(
                        "❌ File সাইজ 20MB-এর বেশি — Telegram API লিমিটের কারণে "
                        "ডাউনলোড সম্ভব না। ছোট সাইজে আবার পাঠান।"
                    )
                    return
                raise
            image_bytes = bytes(await file.download_as_bytearray())
            file_id = document.file_id
            file_unique_id = document.file_unique_id
            if (document.mime_type or "").startswith("application/pdf"):
                try:
                    from pdf2image import convert_from_bytes
                    pages = convert_from_bytes(image_bytes, dpi=200, first_page=1, last_page=1)
                    if not pages:
                        raise ValueError("no pages rendered")
                    buf = BytesIO()
                    pages[0].save(buf, format="JPEG", quality=90)
                    image_bytes = buf.getvalue()
                except Exception as e:
                    log_error(f"PDF first-page render failed: {e}")
                    await instant_msg.edit_text("❌ PDF এর প্রথম পেইজ থেকে ছবি বানানো যায়নি। আবার চেষ্টা করুন।")
                    return
        else:
            await instant_msg.edit_text("❌ দয়া করে একটি Image বা PDF পাঠান।")
            return
        context.user_data['pending_image'] = None  # RAM guard: bytes not held; re-fetched by file_id on demand
        context.user_data['pending_image_file_id'] = file_id
        context.user_data['pending_image_unique_id'] = file_unique_id
        # Speed prefetch (2026-12-18): bytes already downloaded for the
        # type-selection photo — stash them (bounded, queue_state) and
        # pre-warm the MCQ-cache lookup in background, so the button
        # click + claim-download skip download/cache DB query entirely.
        try:
            _prefetch_bytes = (_ingest_shrink(image_bytes)
                               if len(image_bytes) > 1_500_000
                               else image_bytes)
            queue_state.note_prefetch_image(file_unique_id, _prefetch_bytes)
            queue_state.note_recent_upload(file_unique_id)
            asyncio.create_task(
                _prewarm_mcq_cache(file_unique_id, _prefetch_bytes))
        except Exception:
            pass
        # Preread (2026-12-21): image up = pora start. Background e
        # preread row + group topic update; student type select korte
        # korte agent er pora sesh. PDF hole na (file_id pdf, page image
        # na) — real flow ager motoi.
        if not (update.message.document
                and (update.message.document.mime_type or "")
                .startswith("application/pdf")):
            asyncio.create_task(_start_preread(
                context, update.effective_user, update.effective_chat.id,
                file_id, file_unique_id))
        try:
            await instant_msg.delete()
        except Exception:
            pass
        prompts = (await _db(get_prompts_from_db))
        _emoji_strip_re = re.compile(
            r'[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\uFE0F]+\s*'
        )
        clean_names = {k: _emoji_strip_re.sub('', v.get('name', k)).strip() for k, v in prompts.items()}
        keyboard = []
        row = []
        for key in prompts:
            if key == 'qbm_extract':
                continue  # placed separately below, paired with ব্যাখ্যা চাই
            row.append(InlineKeyboardButton(clean_names[key], callback_data=f"genmcq_{key}"))
            if len(row) == 2:
                keyboard.append(row)
                row = []
        if row:
            keyboard.append(row)
        if 'qbm_extract' in prompts:
            keyboard.append([
                InlineKeyboardButton(clean_names['qbm_extract'], callback_data="genmcq_qbm_extract"),
            ])
        _sent = await update.message.reply_photo(
            photo=image_bytes,
            caption=f"""🌟 স্বাগতম {user['first_name']}..!

কোন ধরণের MCQ চান সিলেক্ট করুন""",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=ParseMode.HTML
        )
        _remember_image_for_message(context, _sent.message_id,
                                    file_id, file_unique_id)
    except Exception as e:
        log_error(f"Image handler error: {e}")
        await safe_user_reply(update.message)

async def cmd_txt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(AI_OFF_MSG)


async def cmd_mcq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data['awaiting_mcq_text'] = True
    await update.message.reply_text(
        "📝 এখন MCQ বানানোর জন্য টেক্সট পাঠান (কমপক্ষে ৪-৫ লাইন, ৩০+ শব্দ)।"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.user_data.get('awaiting_mcq_text'):
        return
    context.user_data['awaiting_mcq_text'] = False
    user = get_user_info(update)
    user_id = user['user_id']
    text = update.message.text
    log(f"📝 Text from {user_id} ({len(text)} chars)")
    lines = [line for line in text.split('\n') if line.strip()]
    word_count = len(text.split())
    if len(lines) <= 3 and word_count < 30:
        await update.message.reply_text(
            "❌ **দু:খিত!** 😕\n\nআপনার Text এ Proper info নেই!\nআরো তথ্য দিন, আমি MCQ Practice Tool বানিয়ে দিবো 😃\n\n📝 **টিপস:**\n• কমপক্ষে ৪-৫ লাইন লিখুন\n• বিস্তারিত তথ্য দিন\n• গুরুত্বপূর্ণ পয়েন্ট উল্লেখ করুন\n• ৩০+ শব্দ দিন"
        )
        return
    allowed, usage, limit, is_perm = (await _db(check_access, user_id))
    if not allowed:
        if is_perm:
            await update.message.reply_text(f"❌ আপনার আজকের লিমিট ({limit}) শেষ। আগামীকাল আবার চেষ্টা করুন।")
        else:
            await update.message.reply_text(PREMIUM_MSG)
        return
    context.user_data['pending_text'] = text
    keyboard = [
        [InlineKeyboardButton("⚡ Maximum MCQ", callback_data="txtmcq_max")],
        [InlineKeyboardButton("⚡ Selected MCQ", callback_data="txtmcq_sel")],
    ]
    await update.message.reply_text(
        f"📝 **Text পেয়েছি!** ({len(lines)} লাইন, {word_count} শব্দ)\n\n"
        "MCQ টাইপ সিলেক্ট করুন:\n\n"
        "⚡ **Maximum MCQ** — প্রতিটি লাইন থেকে সর্বোচ্চ সংখ্যক MCQ\n"
        "⚡ **Selected MCQ** — গুরুত্বপূর্ণ তথ্য থেকে নির্বাচিত MCQ\n\n"
        "⏱️ Response Time: 3-8 sec",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=ParseMode.MARKDOWN
    )

# ============================================================
# SECTION 15: CALLBACK HANDLERS
# ============================================================

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data
    user = query.from_user
    chat_id = query.message.chat_id
    log(f"🔘 Callback: {data} from {user.id}")
    try:
        await query.answer()  # instant feedback to user
    except Exception as e:
        log(f"⚠️ query.answer() failed (stale/expired callback): {e}")
    try:
        if data.startswith("mnu"):
            from menu_module import handle_menu_callback
            handled = await handle_menu_callback(update, context)
            if handled:
                return
        if data.startswith("txtmcq_"):
            await handle_text_mcq_generation(query, data.replace("txtmcq_", ""), context)
        elif data.startswith("genmcq_"):
            await handle_mcq_generation(query, data.replace("genmcq_", ""), context)
        elif data.startswith("qaimg_"):
            await handle_creative_from_pending(query, data.replace("qaimg_", ""), context)
        elif data == "explimg":
            await handle_explain_from_pending(query, context)
        elif data.startswith("qbm_"):
            await handle_qbm_extract(query, data.replace("qbm_", ""), user)
        elif data.startswith("crpdf_k_"):
            await handle_creative_pdf(query, data.replace("crpdf_k_", ""), "knowledge")
        elif data.startswith("crpdf_c_"):
            await handle_creative_pdf(query, data.replace("crpdf_c_", ""), "comprehension")
        elif data.startswith("poll_"):
            await handle_poll_solve(query, data.replace("poll_", ""), user)
        elif data.startswith("pcpoll_"):
            from poll_copy import handle_pcpoll_button
            await handle_pcpoll_button(query, data.replace("pcpoll_", ""), context)
        elif data.startswith("quiz_"):
            await handle_quiz_start(query, data.replace("quiz_", ""), user, chat_id)
        elif data.startswith("startquiz_"):
            await send_first_question(query, chat_id)
        elif data.startswith("again_"):
            await handle_poll_solve(query, data.replace("again_", ""), user)
        elif data.startswith("newp_"):
            await handle_new_practice(query, user, 'poll', data.replace("newp_", ""))
        elif data.startswith("newq_"):
            await handle_new_practice(query, user, 'quiz', data.replace("newq_", ""))
        elif data.startswith("retake_"):
            await handle_quiz_start(query, data.replace("retake_", ""), user, chat_id)
        elif data.startswith("mistake_"):
            await handle_mistake_practice(query, user, chat_id, data.replace("mistake_", ""))
        elif data.startswith("back_"):
            await handle_back_to_source(query, data.replace("back_", ""))
        elif data.startswith("del_"):
            quiz_id = data.replace("del_", "")
            kb = [[InlineKeyboardButton("✅ হ্যাঁ, Delete", callback_data=f"delc_{quiz_id}"),
                   InlineKeyboardButton("↩️ না", callback_data="delno")]]
            await query.message.reply_text("🗑️ এই MCQ সেটটি Delete করবেন? এটি আর ফেরত আসবে না।", reply_markup=InlineKeyboardMarkup(kb), reply_to_message_id=query.message.message_id)
        elif data.startswith("delc_"):
            quiz_id = data.replace("delc_", "")
            ok = (await _db(delete_mcq, quiz_id, user.id))
            try:
                await query.message.delete()
            except Exception:
                pass
            if ok:
                orig = query.message.reply_to_message
                if orig:
                    try:
                        await orig.delete()
                    except Exception:
                        pass
                else:
                    await context.bot.send_message(chat_id=chat_id, text="✅ MCQ সেট Delete করা হয়েছে।")
            else:
                await context.bot.send_message(chat_id=chat_id, text="❌ Delete করা যায়নি। আবার চেষ্টা করুন।")
        elif data == "delno":
            try:
                await query.message.delete()
            except Exception:
                await query.message.edit_text("↩️ Delete বাতিল করা হয়েছে।")
        elif data.startswith("editprompt_"):
            await handle_prompt_edit_start(query, data.replace("editprompt_", ""))
        elif data.startswith("viewprompt_"):
            await handle_prompt_view(query, data.replace("viewprompt_", ""))
        elif data == "addprompt":
            await handle_prompt_add(query)
        elif data.startswith("pomo"):
            await handle_pomodoro_callback(query, data)
        elif data.startswith("rev_"):
            await handle_revision_mode(query, data.replace("rev_", ""))
        elif data.startswith("rep_"):
            await handle_report_days(query, int(data.replace("rep_", "")))
        elif data.startswith("cls_s_"):
            await handle_class_subject(query, int(data.replace("cls_s_", "")), context)
        elif data.startswith("prempdf_"):
            await handle_premium_pdf(query, data.replace("prempdf_", ""))
        elif data == "confirm_send":
            await handle_broadcast_confirm(query, context)
        elif data == "cancel_send":
            await query.message.edit_text("❌ Broadcast বাতিল করা হয়েছে।")
        else:
            log(f"⚠️ Unknown callback: {data}")
    except Exception as e:
        log_error(f"Callback error ({data}): {e}")
        await safe_user_reply(query.message)

# ============================================================
# SECTION 16: MCQ GENERATION HANDLER + v4.0 CREATIVE PDF
# ============================================================

async def handle_text_mcq_generation(query, mode: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = query.from_user
    user_id = user.id
    text = context.user_data.get('pending_text')
    if not text:
        await query.message.edit_text("❌ Text ডাটা পাওয়া যায়নি। আবার Text পাঠান।")
        return
    async def _edit_txt(t):
        try:
            await query.message.edit_text(t)
        except Exception:
            pass
    prog_task = asyncio.create_task(live_progress_task(_edit_txt, "Text", total_eta=8))
    try:
        is_max = (mode == "max")
        mcqs, error = await generate_mcq_from_text(text, 'prompt_1', maximize=is_max)
        prog_task.cancel()
        if error:
            retry_kb = [[InlineKeyboardButton("🔄 Send Again", callback_data=f"txtmcq_{mode}")]]
            await query.message.edit_text(f"❌ MCQ বানাতে সমস্যা হয়েছে: {error}", reply_markup=InlineKeyboardMarkup(retry_kb))
            return
        if not mcqs:
            retry_kb = [[InlineKeyboardButton("🔄 Send Again", callback_data=f"txtmcq_{mode}")]]
            await query.message.edit_text("❌ কোনো MCQ তৈরি হয়নি। আরো তথ্য দিন।", reply_markup=InlineKeyboardMarkup(retry_kb))
            return
        src_hash = hashlib.md5(text.encode('utf-8')).hexdigest() + f"_prompt_1_{'max' if is_max else 'sel'}"
        quiz_id = await save_mcq(user_id=user_id, mcqs=(await _db(apply_tag_exp, clean_mcq_options(mcqs))), source_type='text', prompt_type='prompt_1', image_file_id=None, chat_id=None, message_id=None, source_hash=src_hash)
        new_usage = (await _db(increment_usage, user_id))
        user_data = (await _db(get_user, user_id))
        practice_no = user_data.get('practice_count', 1) if user_data else 1
        mode_label = "Maximum MCQ" if is_max else "Selected MCQ"
        caption = generate_caption({'first_name': user.first_name or 'User'}, practice_no, len(mcqs), mode_label)
        allowed, usage, limit, is_perm = (await _db(check_access, user_id))
        keyboard = mcq_set_keyboard(quiz_id, user_id)
        full_caption = f"{caption}\n\n📊 আজকের ব্যবহার: {new_usage}/{limit}"
        await query.message.edit_text(full_caption, reply_markup=InlineKeyboardMarkup(keyboard))
        try:
            await query.message.pin(disable_notification=True)
            client = get_supabase()
            client.table('mcqs').update({'chat_id': query.message.chat_id, 'message_id': query.message.message_id}).eq('quiz_id', quiz_id).execute()
        except Exception as e:
            log_error(f"Pin message failed: {e}")
        context.user_data.pop('pending_text', None)
        log(f"✅ Text MCQ generated ({mode}): {quiz_id} ({len(mcqs)} questions)")
    except Exception as e:
        prog_task.cancel()
        log_error(f"Text MCQ handler error: {e}")
        try:
            await query.message.edit_text(BUSY_MSG)
        except Exception:
            pass

async def _get_pending_image_bytes(context) -> Optional[bytes]:
    """RAM guard: pending image is stored as file_id only; download on demand."""
    b = context.user_data.get('pending_image')
    if b:
        return b
    fid = context.user_data.get('pending_image_file_id')
    if not fid:
        return None
    try:
        f = await context.bot.get_file(fid)
        return _ingest_shrink(bytes(await f.download_as_bytearray()))
    except Exception as e:
        log_error(f"pending image re-fetch failed: {e}")
        return None



def _remember_image_for_message(context, message_id, file_id, unique_id):
    """Ek user por por onek image dile prottek button click jeno nijer
    image tai pay — pending_image sudhu sesh ta rakhe, seta diye click
    korle vul page er job hoto (audit 2026-12-22, Queue #50-54)."""
    try:
        m = context.user_data.setdefault('image_by_message', {})
        m[int(message_id)] = (file_id, unique_id)
        while len(m) > 20:
            m.pop(next(iter(m)))
    except Exception:
        pass


def _image_for_message(context, message_id):
    try:
        m = context.user_data.get('image_by_message') or {}
        hit = m.get(int(message_id))
        if hit:
            return hit
    except Exception:
        pass
    return (context.user_data.get('pending_image_file_id', ''),
            context.user_data.get('pending_image_unique_id', ''))


# ── Muse queue: enqueue image MCQ request ──
def enqueue_mcq_request(user_id: int, chat_id: int, username: str, first_name: str,
                        file_id: str, prompt_type: str, message_id: int = None,
                        file_unique_id: str = None) -> Tuple[Optional[int], int, bool]:
    """Single-job design (owner 2026-12-22): ek image = ekta matro job.
    Image up hole job ta reading phase e thake; type select hole NOTUN
    row na baniye oi job tai generating phase e jay (pending hole sathe
    sathe claimable, reading cholle notes sesh holei claimable, notes
    ready thakle notes shoho claimable). Duplicate pora/MCQ design
    diyei bondho. Returns (queue_id, position, is_duplicate)."""
    client = get_supabase()
    now_iso = datetime.now(timezone.utc).isoformat()
    if file_unique_id:
        for _attempt in range(3):
            r = (client.table('atlasbot_queue').select('*')
                 .eq('user_id', user_id)
                 .eq('file_unique_id', file_unique_id)
                 .in_('status', ['pending', 'working', 'read_done'])
                 .order('id', desc=True).limit(1).execute())
            if not r.data:
                break
            row = r.data[0]
            if row.get('prompt_type') == prompt_type:
                # Double-tap / eki type already cholche — eki job.
                return row['id'], 1, True
            if row.get('prompt_type') != 'preread':
                # Onno type er kaj already cholche — seta alada request,
                # notun job hobe (niche insert).
                break
            reading = row.get('status') == 'working'
            upd = {
                'prompt_type': prompt_type, 'kind': 'image',
                'file_id': file_id, 'chat_id': chat_id,
                'message_id': message_id, 'type_selected_at': now_iso,
                'phase': 'reading' if reading else 'generating',
                'status': 'working' if reading else 'pending',
            }
            if row.get('status') == 'read_done':
                # Reader affinity: je page poreche sei MCQ banabe,
                # claimed_by rekhe affinity window shuru (8s).
                upd['claimed_at'] = now_iso
            try:
                u = (client.table('atlasbot_queue').update(upd)
                     .eq('id', row['id']).eq('status', row['status'])
                     .eq('prompt_type', 'preread').execute())
            except Exception:
                # Unique conflict: eki user+file+type er onno active job
                # ache (legacy/double-tap) — setai return, reading job
                # cancel kore dao jate duplicate na hoy.
                dup = (client.table('atlasbot_queue').select('id')
                       .eq('user_id', user_id).eq('file_id', file_id)
                       .eq('prompt_type', prompt_type)
                       .in_('status', ['pending', 'working'])
                       .order('id', desc=True).limit(1).execute())
                if dup.data:
                    cancel_preread_for(file_unique_id,
                                       'superseded by active job', user_id)
                    return dup.data[0]['id'], 1, True
                raise
            if u.data:
                queue_state.note_enqueued(row['id'])
                return row['id'], 1, False
            # Race: status/prompt bodle geche (claim ba notes finish) —
            # abar pore transition koro.
    try:
        ins = client.table('atlasbot_queue').insert({
            'user_id': user_id, 'chat_id': chat_id, 'username': username,
            'first_name': first_name, 'kind': 'image', 'file_id': file_id,
            'prompt_type': prompt_type, 'status': 'pending',
            'phase': 'generating', 'message_id': message_id,
            'file_unique_id': file_unique_id,
            'type_selected_at': now_iso,
        }).execute()
    except Exception:
        dup = (client.table('atlasbot_queue').select('id')
               .eq('user_id', user_id).eq('file_id', file_id)
               .eq('prompt_type', prompt_type)
               .in_('status', ['pending', 'working'])
               .order('id', desc=True).limit(1).execute())
        if dup.data:
            return dup.data[0]['id'], 1, True
        raise
    qid = ins.data[0]['id']
    queue_state.note_enqueued(qid)
    return qid, 1, False


# ── Preread (2026-12-21 owner universal rule: image up = pora start) ──
# Student image dilei, type select er AGEI, ekta preread queue row jay.
# Agent first-grab claim kore page pore notes save kore (poll na, student
# ke kichu na). Type select hole real row er claim e notes include hoy,
# MCQ banano druto hoy. Notes na thakle normal flow, wait kokhono na.
# Kill switch: PREREAD_ENABLED=0. Usage count bare na.
def enqueue_preread_request(user_id: int, chat_id: int, username: str,
                            first_name: str, file_id: str,
                            file_unique_id: str) -> Optional[int]:
    """Insert preread row unless notes/active preread already exists for
    this page (file_unique_id). Returns queue id or None (skip)."""
    if not file_unique_id:
        return None
    client = get_supabase()
    # Notes already saved for this page -> pora hoye geche, abar na.
    try:
        r = (client.table('atlasbot_mcq_cache').select('file_unique_id')
             .eq('file_unique_id', file_unique_id)
             .eq('prompt_type', 'preread').limit(1).execute())
        if r.data:
            return None
    except Exception:
        pass
    # Nijer active job already ache (reading/generating/read_done) ->
    # notun job na, ektai job phase onujayi egobe. Onno student er job
    # thakle nijer job hobe, kintu claim er somoy server duplicate
    # pora/generation atkabe (leader/follower) + cache broadcast debe.
    try:
        r = (client.table('atlasbot_queue').select('id')
             .eq('user_id', user_id)
             .eq('file_unique_id', file_unique_id)
             .in_('status', ['pending', 'working', 'read_done'])
             .limit(1).execute())
        if r.data:
            return None
    except Exception:
        pass
    try:
        ins = client.table('atlasbot_queue').insert({
            'user_id': user_id, 'chat_id': chat_id, 'username': username,
            'first_name': first_name, 'kind': 'preread', 'file_id': file_id,
            'prompt_type': 'preread', 'status': 'pending',
            'phase': 'reading',
            'message_id': None, 'file_unique_id': file_unique_id,
        }).execute()
    except Exception as e:
        log_error(f"preread enqueue failed: {e}")
        return None
    qid = ins.data[0]['id']
    queue_state.note_enqueued(qid)
    return qid


def cancel_preread_for(file_unique_id: str, reason: str,
                       user_id: int = None) -> list:
    """Ek kaj ekjon (owner 2026-12-21): real kaj/cache delivery hoye gele
    eki image er preread pending hok ba working hok cancel — 2 jon eki
    page porbe na. Working preread agent finish e 409 pabe, retry na."""
    if not file_unique_id:
        return []
    try:
        q = (get_supabase().table('atlasbot_queue').update({
            'status': 'failed',
            'done_at': datetime.now(timezone.utc).isoformat(),
            'error': reason}).eq('file_unique_id', file_unique_id).in_(
            'status', ['pending', 'working', 'read_done']))
        if user_id:
            # Cache hit: sudhu nijer job cancel, onno student er kaj na.
            q = q.eq('user_id', user_id)
        else:
            q = q.eq('prompt_type', 'preread')
        r = q.execute()
        ids = [row['id'] for row in (r.data or [])]
        for _qid in ids:
            queue_state.note_left_pending(_qid)
        return ids
    except Exception as e:
        log_error(f"preread cancel failed: {e}")
        return []


async def _start_preread(context, user, chat_id: int, file_id: str,
                         file_unique_id: str) -> None:
    """Background, image receive er sathe sathei: preread row + group
    topic 27 e photo update (pora start). Student er button flow te
    kono delay na, student ke kichu pathano hoy na."""
    if os.getenv('PREREAD_ENABLED', '1') == '0':
        return
    try:
        qid = await _db(enqueue_preread_request, user.id, chat_id,
                        user.username or '', user.first_name or '',
                        file_id, file_unique_id)
        if not qid:
            return
        log(f"📖 Queue #{qid} reading phase enqueued user={user.id}")
        who = user.first_name or 'Student'
        if user.username:
            who += f" (@{user.username})"
        caption = (f"📖 Image এসেছে — পড়া শুরু (Queue #{qid})\n"
                   f"👤 {who}\n"
                   f"⏳ Type select করার আগেই page পড়া হচ্ছে")
        kwargs = {}
        if QUEUE_TOPIC_ID:
            kwargs['message_thread_id'] = QUEUE_TOPIC_ID
        try:
            sent = await context.bot.send_photo(chat_id=QUEUE_GROUP_ID,
                                         photo=file_id, caption=caption,
                                         **kwargs)
            try:
                get_supabase().table('atlasbot_queue').update(
                    {'group_message_id': sent.message_id}).eq('id', qid).execute()
            except Exception:
                pass
        except Exception as e:
            # Alada text message na (owner rule): image message na gele
            # porer stage e server image pathiye caption e update debe.
            log_error(f"preread group photo failed: {e}")
    except Exception as e:
        log_error(f"preread start failed: {e}")


async def _notify_queue_group(context, qid: int, prompt_type: str, user, file_id: str,
                              type_label: str = None) -> None:
    if not type_label:
        type_label = await _db(get_prompt_display_name, prompt_type)
    who = user.first_name or 'Student'
    if user.username:
        who += f" (@{user.username})"
    _claim_line = "⏳ Agent claim korbe"
    try:
        _r = get_supabase().table('atlasbot_queue').select(
            'claimed_by,status,phase').eq('id', qid).limit(1).execute()
        if _r.data and _r.data[0].get('claimed_by'):
            _cb = _r.data[0]['claimed_by']
            _claim_line = (f"🤖 Claim: {_cb}\n"
                           f"📖 {_cb} claim koreche — page porche, "
                           f"ekhon MCQ banabe")
    except Exception:
        pass
    caption = (f"📥 Queue #{qid} — MCQ request\n"
               f"📋 Type: {type_label}\n"
               f"👤 {who}\n"
               f"{_claim_line}")
    kwargs = {}
    if QUEUE_TOPIC_ID:
        kwargs['message_thread_id'] = QUEUE_TOPIC_ID
    try:
        gid = None
        try:
            r = get_supabase().table('atlasbot_queue').select('group_message_id').eq('id', qid).limit(1).execute()
            gid = r.data[0].get('group_message_id') if r.data else None
        except Exception:
            gid = None
        if gid:
            await context.bot.edit_message_caption(chat_id=QUEUE_GROUP_ID,
                message_id=gid, caption=caption)
        else:
            sent = await context.bot.send_photo(chat_id=QUEUE_GROUP_ID, photo=file_id,
                                         caption=caption, **kwargs)
            try:
                get_supabase().table('atlasbot_queue').update(
                    {'group_message_id': sent.message_id}).eq('id', qid).execute()
            except Exception:
                pass
    except Exception as e:
        # Alada text message na (owner rule), caption edit/photo retry
        # server er porer stage update e hobe.
        log_error(f"queue group photo notify failed: {e}")


def _queue_status(qid: int) -> str:
    try:
        r = get_supabase().table('atlasbot_queue').select('status').eq('id', qid).limit(1).execute()
        return r.data[0]['status'] if r.data else 'done'
    except Exception:
        return 'working'


async def _queue_progress_task(message, qid: int, type_label: str) -> None:
    """Old API-era live progress: caption of the photo message edits every
    ~1.5s (live_progress_task, ETA 12) until Muse delivers the final
    caption (queue row done/failed). Student sees exactly the old sequence;
    queue info stays internal/group-only.

    Speed (2026-12-18): registered in queue_state so deliver's
    progress-stop call cancels+awaits this task (no 2.5s race sleep);
    edit guard is the in-memory stopped flag, DB status is only a 5s
    fallback (was: DB query every 1.5s edit + every 2s loop, ~40/req)."""
    queue_state.register_progress(qid, asyncio.current_task())
    async def _edit_cap(t):
        # Race guard (2026-12-18 bug): never progress-edit after deliver
        # stops us, or this edit overwrites the final caption and strips
        # the inline keyboard (edit_caption without reply_markup).
        if queue_state.progress_stopped(qid):
            return
        await message.edit_caption(caption=t)
    prog = asyncio.create_task(live_progress_task(_edit_cap, "Image", total_eta=12, type_label=type_label))
    try:
        for i in range(120):  # max ~30 min at 5s fallback checks
            await asyncio.sleep(15)
            if queue_state.progress_stopped(qid):
                break
            status = await _db(_queue_status, qid)
            if status != 'pending':
                # Claimed/done/failed: drop from in-memory pending count so
                # the 5s poll stops waking Muse for this row.
                queue_state.note_left_pending(qid)
            if status in ('done', 'failed'):
                queue_state.mark_progress_stopped(qid)
                break
    except asyncio.CancelledError:
        pass
    finally:
        prog.cancel()
        try:
            await prog
        except Exception:
            pass
        queue_state.unregister_progress(qid)


def _mcq_cache_lookup(file_unique_id: str, prompt_type: str):
    """Same page (file_unique_id) + same type generated before -> reuse set."""
    if not file_unique_id:
        return None
    try:
        r = (get_supabase().table('atlasbot_mcq_cache').select('mcqs')
             .eq('file_unique_id', file_unique_id)
             .eq('prompt_type', prompt_type).limit(1).execute())
        if r.data:
            mcqs = r.data[0]['mcqs']
            return json.loads(mcqs) if isinstance(mcqs, str) else mcqs
    except Exception as e:
        log_error(f"mcq cache lookup failed: {e}")
    return None


def _mcq_cache_lookup_all(file_unique_id: str) -> dict:
    """All cached types for a page in ONE query (pre-warm on image receive)."""
    out = {}
    if not file_unique_id:
        return out
    try:
        r = (get_supabase().table('atlasbot_mcq_cache')
             .select('prompt_type,mcqs')
             .eq('file_unique_id', file_unique_id).execute())
        for row in (r.data or []):
            mcqs = row['mcqs']
            out[row['prompt_type']] = (json.loads(mcqs)
                                       if isinstance(mcqs, str) else mcqs)
    except Exception as e:
        log_error(f"mcq cache pre-warm failed: {e}")
    return out


def _mcq_cache_fp_index() -> list:
    """Recent cache fingerprints for near-duplicate matching (background
    pre-warm only; capped so the query stays light as cache grows —
    older pages remain exact-match only)."""
    try:
        r = (get_supabase().table('atlasbot_mcq_cache')
             .select('file_unique_id,prompt_type,phash')
             .not_.is_('phash', 'null')
             .order('created_at', desc=True).limit(1000).execute())
        return r.data or []
    except Exception as e:
        log_error(f"mcq cache fp index failed: {e}")
        return []

async def _prewarm_mcq_cache(file_unique_id: str, image_bytes: bytes = None) -> None:
    """Background on image receive: click path then needs no cache query.
    Also computes this page's fingerprint + fetches the cache fingerprint
    index for near-duplicate matching. NOTE: this is cache lookup only —
    no MCQ generation happens before the student picks a type."""
    try:
        cached_index = queue_state.get_fp_index_cache()
        cache, fp_index, fp_vec = await asyncio.gather(
            _db(_mcq_cache_lookup_all, file_unique_id),
            asyncio.sleep(0, result=cached_index) if cached_index is not None
            else _db(_mcq_cache_fp_index),
            _db(page_fp.fingerprint, image_bytes) if image_bytes
            else asyncio.sleep(0, result=None))
        if cached_index is None:
            queue_state.note_fp_index_cache(fp_index)
        # Pre-decode fingerprints here (background) so the click path
        # only does distance arithmetic.
        for r in fp_index:
            if 'vec' not in r:
                r['vec'] = page_fp.decode(r.get('phash'))
        queue_state.note_prefetch_cache(file_unique_id, cache)
        queue_state.note_prefetch_fp(file_unique_id, fp_vec, fp_index)
    except Exception:
        pass


async def _deliver_cached_mcqs(query, context, user, prompt_type, type_label,
                               file_id, cached_mcqs, started,
                               unique_id: str = '') -> bool:
    """Cache hit: instant old-style delivery by the bot itself (no queue)."""
    try:
        mcqs = shuffle_mcq_answers(clean_mcq_options(
            [dict(m) for m in cached_mcqs]))
        await _db(increment_usage, user.id)
        quiz_id = await save_mcq(
            user_id=user.id, mcqs=mcqs, source_type='image',
            prompt_type=prompt_type, image_file_id=file_id,
            chat_id=query.message.chat_id,
            message_id=query.message.message_id)
        u = (await _db(get_user, user.id)) or {}
        caption = generate_caption(
            {'first_name': user.first_name or 'User'},
            u.get('practice_count', 1) or 1, len(mcqs), type_label,
            elapsed_secs=time.time() - started)
        caption += (f"\n\n📊 আজকের ব্যবহার: {u.get('usage_count', 0) or 0}"
                    f"/{u.get('daily_limit', 5) or 5}")
        await query.message.edit_caption(
            caption=caption,
            reply_markup=InlineKeyboardMarkup(
                mcq_set_keyboard(quiz_id, user.id)))
        try:
            await context.bot.pin_chat_message(
                chat_id=query.message.chat_id,
                message_id=query.message.message_id,
                disable_notification=True)
        except Exception:
            pass
        # Group update eki image caption e (cache cancel block niche
        # caption edit kore), alada text message na.
        log(f"⚡ MCQ cache hit ({prompt_type}) user={user.id} quiz={quiz_id}")
        # Cache diyei MCQ hoye geche — eki image er preread ar dorkar nai,
        # pending/working jai hok cancel (duplicate pora bondho).
        if unique_id:
            async def _cancel_preread_bg():
                ids = await _db(cancel_preread_for, unique_id,
                                'superseded by cache hit', user.id)
                for _pid in ids or []:
                    try:
                        _r = get_supabase().table('atlasbot_queue').select(
                            'group_message_id').eq('id', _pid).limit(1).execute()
                        _gid = _r.data[0].get('group_message_id') if _r.data else None
                        if _gid:
                            await context.bot.edit_message_caption(
                                chat_id=QUEUE_GROUP_ID, message_id=_gid,
                                caption=(f"📥 Queue #{_pid} — MCQ request\n"
                                         f"📋 Type: {type_label}\n"
                                         f"👤 {user.first_name or 'Student'}\n"
                                         f"⚡ Cache theke instant {len(mcqs)}ta "
                                         f"MCQ pathano hoyeche"))
                    except Exception:
                        pass
            asyncio.create_task(_cancel_preread_bg())
        return True
    except Exception as e:
        log_error(f"cached delivery failed, falling back to queue: {e}")
        return False


async def handle_mcq_generation(query, prompt_type: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Type button click -> Muse queue, student flow EXACTLY as API era:
    photo caption live-progress, then final caption + mcq_set_keyboard + pin
    (delivered by Muse). No queue wording to the student."""
    user = query.from_user
    file_id, unique_id = _image_for_message(context,
                                            query.message.message_id)
    if not file_id:
        try:
            await query.answer("⏳ সেশন শেষ হয়ে গেছে — ছবিটি আবার পাঠান", show_alert=True)
        except Exception:
            pass
        await query.message.reply_text("⏳ সেশন শেষ হয়ে গেছে (expired)।\n📸 অনুগ্রহ করে ছবিটি আবার পাঠান।")
        return
    started = time.time()
    # Speed: pre-warmed cache (image receive) = no DB query on click;
    # otherwise type label + cache lookup run in parallel, not serial.
    warmed, pre_cache = queue_state.get_prefetch_cache(unique_id)
    if warmed:
        type_label = await _db(get_prompt_display_name, prompt_type)
        cached = pre_cache.get(prompt_type)
    else:
        type_label, cached = await asyncio.gather(
            _db(get_prompt_display_name, prompt_type),
            _db(_mcq_cache_lookup, unique_id, prompt_type))
    if cached and await _deliver_cached_mcqs(
            query, context, user, prompt_type, type_label, file_id,
            cached, started, unique_id):
        return
    # Near-duplicate cache (2026-12-18): exact file miss but same page
    # re-sent with same framing (recompressed/resized) -> instant cached
    # delivery. Strict threshold + ambiguity guard in page_fp; a miss or
    # any doubt falls through to the normal queue. Kill switch:
    # PHASH_CACHE_ENABLED=0.
    if os.getenv('PHASH_CACHE_ENABLED', '1') != '0':
        try:
            fp_vec, fp_index = queue_state.get_prefetch_fp(unique_id)
            if fp_vec is None or not fp_index:
                # Type select khub druto (prewarm sesh hoy nai) — ekhoni
                # fingerprint baniye check koro. Na hole cache e MCQ thaka
                # sotteo notun queue hoye duplicate MCQ bane (2026-12-21
                # Queue #47/#48 case).
                _img = queue_state.get_prefetch_image(unique_id)
                if _img and fp_vec is None:
                    fp_vec = await _db(page_fp.fingerprint, _img)
                if not fp_index:
                    fp_index = queue_state.get_fp_index_cache() or \
                        await _db(_mcq_cache_fp_index)
            match = page_fp.best_match_vecs(
                fp_vec,
                [(r['file_unique_id'],
                  r.get('vec') or page_fp.decode(r.get('phash')))
                 for r in fp_index
                 if r.get('prompt_type') == prompt_type
                 and r.get('file_unique_id') != unique_id])
            if match:
                matched_uid, dist = match
                near = await _db(_mcq_cache_lookup, matched_uid, prompt_type)
                if near and await _deliver_cached_mcqs(
                        query, context, user, prompt_type, type_label,
                        file_id, near, started, unique_id):
                    log(f"⚡ Near-duplicate cache hit ({prompt_type}) "
                        f"dist={dist:.4f} user={user.id}")
                    return
        except Exception as e:
            log_error(f"near-duplicate cache check failed: {e}")
    try:
        qid, position, is_dup = await _db(
            enqueue_mcq_request, user.id, query.message.chat_id,
            user.username or '', user.first_name or '', file_id, prompt_type,
            query.message.message_id, unique_id or None)
    except Exception as e:
        log_error(f"enqueue failed: {e}")
        try:
            await query.message.edit_caption(caption=BUSY_MSG)
        except Exception:
            pass
        return
    log(f"📥 Queue #{qid} enqueued ({prompt_type}) user={user.id} pos={position} dup={is_dup}")
    # Progress caption first (student-visible), usage+group notify in
    # parallel background — neither blocks pickup (hook polls memory).
    asyncio.create_task(_queue_progress_task(query.message, qid, type_label))
    if not is_dup:
        async def _post_enqueue():
            async def _inc_and_stash():
                # Stash post-increment caption numbers for claim/deliver
                # (deliver then needs no usage SQL query).
                usage = await _db(increment_usage_full, user.id)
                if usage:
                    queue_state.note_usage(qid, usage)
            await asyncio.gather(
                _inc_and_stash(),
                _notify_queue_group(context, qid, prompt_type, user,
                                    file_id, type_label),
                return_exceptions=True)
        asyncio.create_task(_post_enqueue())


# ── v4.0: Creative (জ্ঞানমূলক/অনুধাবনমূলক) from fresh image ──
async def handle_explain_from_pending(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    await query.message.reply_text(AI_OFF_MSG)


async def handle_creative_from_pending(query, ctype_short: str, context: ContextTypes.DEFAULT_TYPE) -> None:
    """User pressed জ্ঞানমূলক/অনুধাবনমূলক on a freshly sent image:
       1) save image as a lightweight mcqs row (for file_id reference)
       2) call exam_server creative-pdf API
    """
    user = query.from_user
    ctype = "knowledge" if ctype_short == "k" else "comprehension"
    label = "🧠 জ্ঞানমূলক" if ctype == "knowledge" else "💡 অনুধাবনমূলক"
    image_file_id, _uid = _image_for_message(context, query.message.message_id)
    if not image_file_id:
        try:
            await query.answer("⏳ সেশন শেষ হয়ে গেছে — ছবিটি আবার পাঠান", show_alert=True)
        except Exception:
            pass
        await query.message.reply_text("⏳ সেশন শেষ হয়ে গেছে (expired)।\n📸 অনুগ্রহ করে ছবিটি আবার পাঠান।")
        return
    # Save a stub row so exam_server can resolve image by quiz_id
    quiz_id = await save_mcq(user_id=user.id, mcqs=[], source_type=f'creative_{ctype}', prompt_type='prompt_1',
                       image_file_id=image_file_id, chat_id=query.message.chat_id, message_id=query.message.message_id)
    await handle_creative_pdf(query, quiz_id, ctype)

def _normalize_qbm_answers(mcqs: List[Dict]) -> List[Dict]:
    """v4.3 fix: qbm_extract prompt outputs answer as a LETTER string ('A'/'B'/'C'/'D'),
    but poll/quiz solve expects an integer option index. Without this conversion,
    int('A') raises ValueError and silently defaults to 0 (always shows option A as
    correct, ignoring the actual answer from the page). Converts letter -> index,
    and safely passes through already-integer answers untouched."""
    letter_map = {'A': 0, 'B': 1, 'C': 2, 'D': 3, 'ক': 0, 'খ': 1, 'গ': 2, 'ঘ': 3}
    out = []
    for m in mcqs:
        m2 = dict(m)
        ans = m2.get('answer', 0)
        if isinstance(ans, str):
            ans_clean = ans.strip().upper().rstrip('.):')
            m2['answer'] = letter_map.get(ans_clean, 0)
        else:
            try:
                m2['answer'] = int(ans)
            except (TypeError, ValueError):
                m2['answer'] = 0
        out.append(m2)
    return out

async def handle_qbm_extract(query, quiz_id: str, user) -> None:
    """v4.3: 'শুধুমাত্র পেইজে থাকা MCQ' — QuizBot's /qbm logic ported: only
    extracts existing MCQs already printed on the page, never generates
    new ones. Uses qbm_extract prompt with strict extract-only rules."""
    mcq_data = await get_mcq(quiz_id)
    if not mcq_data or not mcq_data.get('image_file_id'):
        await query.message.reply_text("❌ মূল ইমেজ পাওয়া যায়নি।")
        return
    image_file_id = mcq_data['image_file_id']
    wait_msg = await query.message.reply_text(
        "📌 পেইজে থাকা MCQ খোঁজা হচ্ছে..."
    )
    async def _edit_wait(t):
        await wait_msg.edit_text(t)
    prog_task = asyncio.create_task(live_progress_task(_edit_wait, "Page", total_eta=35))
    try:
        file = await application.bot.get_file(image_file_id)
        image_bytes = bytes(await file.download_as_bytearray())
    except Exception as e:
        prog_task.cancel()
        log_error(f"QBM image download failed: {e}")
        await wait_msg.edit_text("❌ ইমেজ ডাউনলোড করতে সমস্যা হয়েছে।")
        return

    mcqs, error = await generate_mcq_from_image(image_bytes, 'qbm_extract')
    prog_task.cancel()
    if error or not mcqs:
        await wait_msg.edit_text(error or AI_OFF_MSG)
        return

    new_mcqs = (await _db(apply_tag_exp, clean_mcq_options(_normalize_qbm_answers(mcqs))))
    new_quiz_id = await save_mcq(
        user_id=user.id, mcqs=new_mcqs, source_type='image',
        prompt_type='qbm_extract', image_file_id=image_file_id,
        chat_id=None, message_id=None
    )
    try:
        await wait_msg.delete()
    except Exception:
        pass
    kb = [
        [InlineKeyboardButton("📊 Poll Solve", callback_data=f"poll_{new_quiz_id}"), InlineKeyboardButton("📝 Quiz Solve", callback_data=f"quiz_{new_quiz_id}")],
        [InlineKeyboardButton("🌐 Website Exam", url=f"{RENDER_URL}/exam/{new_quiz_id}?uid={user.id}")],
    ]
    await query.message.reply_text(
        f"✅ **পেইজে থাকা {len(new_mcqs)}টি MCQ পাওয়া গেছে!**",
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(kb)
    )

async def handle_creative_pdf(query, quiz_id: str, ctype: str) -> None:
    await query.message.reply_text(AI_OFF_MSG)



# ============================================================
# SECTION 17: POLL SOLVE HANDLER
# ============================================================

async def handle_poll_solve(query, quiz_id: str, user) -> None:
    log(f"📊 Poll solve: {quiz_id}")
    mcq_data = await get_mcq(quiz_id)
    if not mcq_data:
        await query.message.reply_text("❌ MCQ data পাওয়া যায়নি।")
        return
    mcqs = (await _db(apply_tag_exp, clean_mcq_options(mcq_data['mcqs'])))
    total = len(mcqs)
    image_file_id = mcq_data.get('image_file_id')
    if image_file_id:
        async def _send_pre_image():
            await query.message.chat.send_photo(
                photo=image_file_id,
                caption=f"📊 **Poll Session Ready!**\n━━━━━━━━━━━━━━━━━━━━━━\n📝 Total Questions: {total}\n📋 Type: {(await _db(get_prompt_display_name, mcq_data.get('prompt_type','prompt_1')))}\n━━━━━━━━━━━━━━━━━━━━━━\n\n{get_ayat(None)}",
                parse_mode=ParseMode.MARKDOWN
            )
        try:
            asyncio.create_task(_send_pre_image())
        except Exception as e:
            log_error(f"Failed to send pre-poll image: {e}")
    else:
        await query.message.reply_text(f"📊 **Poll Session Ready!**\n━━━━━━━━━━━━━━━━━━━━━━\n📝 Total Questions: {total}\n━━━━━━━━━━━━━━━━━━━━━━\n\n{get_ayat(None)}", parse_mode=ParseMode.MARKDOWN)
    await query.message.reply_text(f"📊 {total} টি Poll পাঠানো শুরু হচ্ছে...")
    await send_countdown(query.message.chat_id)
    for i, mcq in enumerate(mcqs):
        try:
            q_text = format_poll_question(mcq, i + 1)
            exp_text = format_explanation(mcq)
            options = [_strip_html_text(o)[:100] for o in mcq['options'][:4]]
            correct_id = mcq.get('answer', 0)
            try:
                correct_id = int(correct_id)
            except (TypeError, ValueError):
                correct_id = 0
            if correct_id >= len(options) or correct_id < 0:
                correct_id = 0
            await query.message.chat.send_poll(
                question=q_text, options=options, type=Poll.QUIZ,
                correct_option_id=correct_id, explanation=exp_text, is_anonymous=True,
            )
            if i < total - 1:
                await asyncio.sleep(POLL_DELAY)
        except Exception as e:
            log_error(f"Poll {i+1} send error: {e}")
            continue
    keyboard = [
        [InlineKeyboardButton("🔄 Again Practice", callback_data=f"again_{quiz_id}"), InlineKeyboardButton("🆕 New Practice", callback_data=f"newp_{quiz_id}")],
        [InlineKeyboardButton("📸 Back to Source", callback_data=f"back_{quiz_id}")],
        [share_button(quiz_id, user.id if user else 0)],
        [InlineKeyboardButton("🌐 Atlas Website", url="https://atlascourses.com"), InlineKeyboardButton("▶️ Atlas YouTube", url="https://www.youtube.com/@atlasprep")]
    ]
    await query.message.chat.send_message(f"✅ Total {total} টি poll পাঠানো হয়েছে।", reply_markup=InlineKeyboardMarkup(keyboard))

# ============================================================
# SECTION 18: QUIZ SOLVE HANDLER
# ============================================================

async def handle_quiz_start(query, quiz_id: str, user, chat_id: int) -> None:
    log(f"📝 Quiz start: {quiz_id}")
    mcq_data = await get_mcq(quiz_id)
    if not mcq_data:
        await query.message.reply_text("❌ MCQ data পাওয়া যায়নি।")
        return
    mcqs = clean_mcq_options(mcq_data['mcqs'])
    random.shuffle(mcqs)
    mcqs = (await _db(apply_tag_exp, mcqs))
    total = len(mcqs)
    settings = (await _db(get_all_settings))
    timer = int(settings.get('timer_seconds', DEFAULT_TIMER))
    neg_mark = abs(float(settings.get('negative_mark', DEFAULT_NEGATIVE_MARK)))
    quiz_state = {
        'quiz_id': quiz_id, 'mcqs': mcqs, 'current_index': 0, 'answers': {},
        'correct': 0, 'wrong': 0, 'skipped': 0, 'start_time': time.time(),
        'timer': timer, 'neg_mark': neg_mark, 'current_poll_id': None,
    }
    (await _db(save_active_quiz, chat_id, quiz_state))
    image_file_id = mcq_data.get('image_file_id')
    prompt_name = (await _db(get_prompt_display_name, mcq_data.get('prompt_type', 'prompt_1')))
    ready_text = (
        f"📝 **Quiz Ready!**\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📋 Total Questions: {total}\n⏱️ Per Question: {timer} সেকেন্ড\n"
        f"📊 Negative Mark: -{neg_mark}\n📋 Type: {prompt_name}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n{get_ayat(None)}\n\nপ্রস্তুত? শুরু করুন! 🚀"
    )
    keyboard = [[InlineKeyboardButton("▶️ Start Quiz", callback_data=f"startquiz_{quiz_id}")]]
    if image_file_id:
        async def _send_ready_photo():
            try:
                await query.message.chat.send_photo(photo=image_file_id, caption=ready_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)
            except Exception:
                await query.message.reply_text(ready_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)
        asyncio.create_task(_send_ready_photo())
    else:
        await query.message.reply_text(ready_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

async def send_first_question(query, chat_id: int) -> None:
    quiz = (await _db(get_active_quiz, chat_id))
    if not quiz:
        await query.message.reply_text("❌ Quiz session expired। আবার শুরু করুন।")
        return
    # Owner rule: Start Quiz tap hole button vanish, double start na.
    try:
        await query.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if quiz.get('started'):
        return
    quiz['started'] = True
    quiz['start_message_id'] = query.message.message_id
    quiz['current_index'] = 0
    (await _db(save_active_quiz, chat_id, quiz))
    await send_countdown(chat_id)
    await send_quiz_poll(chat_id)

async def send_quiz_poll(chat_id: int) -> None:
    quiz = (await _db(get_active_quiz, chat_id))
    if not quiz:
        return
    idx = quiz['current_index']
    mcqs = quiz['mcqs']
    if idx >= len(mcqs):
        await end_quiz(chat_id)
        return
    mcq = mcqs[idx]
    total = len(mcqs)
    timer = quiz['timer']
    q_text = format_poll_question(mcq, idx + 1)
    exp_text = format_explanation(mcq)
    options = [_strip_html_text(o)[:100] for o in mcq['options'][:4]]  # max 100 chars per option
    q_text = q_text[:300]  # max 300 chars for question
    correct_id = mcq.get('answer', 0)
    try:
        correct_id = int(correct_id)
    except (TypeError, ValueError):
        correct_id = 0
    if correct_id >= len(options) or correct_id < 0:
        correct_id = 0
    try:
        _reply_id = quiz.get('start_message_id')
        msg = await application.bot.send_poll(
            chat_id=chat_id, question=q_text, options=options, type=Poll.QUIZ,
            correct_option_id=correct_id, explanation=exp_text, is_anonymous=False, open_period=timer,
            **({'reply_to_message_id': _reply_id} if _reply_id else {}),
        )
        poll_id = msg.poll.id
        quiz['current_poll_id'] = poll_id
        _poll_chat_map[poll_id] = chat_id
        if len(_poll_chat_map) > 5000:
            # unbounded dict growth guard (prevents slow OOM under heavy load) —
            # oldest entries evicted first (dict preserves insertion order)
            for _k in list(_poll_chat_map.keys())[:1000]:
                _poll_chat_map.pop(_k, None)
        old_task = _timer_tasks.pop(chat_id, None)
        if old_task and not old_task.done():
            old_task.cancel()
        task = asyncio.create_task(_quiz_timer_task(chat_id, timer + 0.1))
        _timer_tasks[chat_id] = task
        (await _db(save_active_quiz, chat_id, quiz))
        log(f"📊 Quiz poll sent: Q{idx+1}/{total} chat={chat_id}")
    except Exception as e:
        log_error(f"Send quiz poll error: {e}")
        quiz['skipped'] += 1
        quiz['current_index'] += 1
        (await _db(save_active_quiz, chat_id, quiz))
        await asyncio.sleep(0.5)
        await send_quiz_poll(chat_id)

async def _quiz_timer_task(chat_id: int, delay: float) -> None:
    await asyncio.sleep(delay)
    quiz = (await _db(get_active_quiz, chat_id))
    if not quiz:
        return
    log(f"⏱️ Timer expired chat={chat_id}, auto-next")
    quiz['skipped'] += 1
    quiz['answers'][quiz['current_index']] = -1
    quiz['current_index'] += 1
    (await _db(save_active_quiz, chat_id, quiz))
    await send_quiz_poll(chat_id)

async def handle_poll_answer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    answer = update.poll_answer
    poll_id = answer.poll_id
    user_id = answer.user.id
    # v4.0: 6h check-in poll feedback
    if poll_id in _checkin_polls:
        _checkin_polls.pop(poll_id, None)
        try:
            fb = random.choice([
                "💪 দারুণ! তোমার জবাব পেলাম! ধারাবাহিকতাই সাফল্যের চাবিকাঠি!",
                "🌟 মাশাআল্লাহ! নিজের খবর জানানোর জন্য ধন্যবাদ!",
                "🚀 Keep going! প্রতিদিন একটু একটু করেই বড় সাফল্য আসে!",
            ])
            await application.bot.send_message(
                chat_id=user_id,
                text=f"{fb}\n\n{get_ayat(None)}\n\n📸 এখনই একটা Image পাঠিয়ে আজকের Practice শুরু করে ফেলো! 💪"
            )
        except Exception:
            pass
        return
    chat_id = _poll_chat_map.get(poll_id)
    if not chat_id:
        return
    quiz = (await _db(get_active_quiz, chat_id))
    if not quiz:
        return
    task = _timer_tasks.pop(chat_id, None)
    if task and not task.done():
        task.cancel()
    idx = quiz['current_index']
    if idx >= len(quiz['mcqs']):
        return
    mcq = quiz['mcqs'][idx]
    correct = mcq.get('answer', 0)
    if answer.option_ids and len(answer.option_ids) > 0:
        chosen = answer.option_ids[0]
        quiz['answers'][idx] = chosen
        if chosen == correct:
            quiz['correct'] += 1
        else:
            quiz['wrong'] += 1
    else:
        quiz['skipped'] += 1
        quiz['answers'][idx] = -1
    quiz['current_index'] += 1
    (await _db(save_active_quiz, chat_id, quiz))
    await send_quiz_poll(chat_id)

async def end_quiz(chat_id: int) -> None:
    global _poll_chat_map
    quiz = (await _db(get_active_quiz, chat_id))
    if not quiz:
        return
    total = len(quiz['mcqs'])
    correct = quiz['correct']
    wrong = quiz['wrong']
    skipped = quiz['skipped']
    time_taken = int(time.time() - quiz['start_time'])
    neg_mark = quiz['neg_mark']
    penalty = wrong * neg_mark
    final_mark = correct - penalty
    percentage = (correct / total * 100) if total > 0 else 0
    feedback = get_feedback(percentage)
    ayat = get_ayat(percentage)
    mins = time_taken // 60
    secs = time_taken % 60
    time_str = f"{mins}m {secs}s" if mins > 0 else f"{secs}s"
    result_text = (
        f"🎯 **QUIZ RESULT**\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 Total: {total}\n✅ Right: {correct}\n❌ Wrong: {wrong}\n⏭️ Skipped: {skipped}\n⏱️ Time: {time_str}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 **Negative Mark:**\n❌ {wrong} × {neg_mark} = -{penalty:.2f}\n"
        f"📊 Final Mark: **{final_mark:.2f}/{total}**\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"{feedback}\n\n{ayat}"
    )
    quiz_id = quiz['quiz_id']
    _last_quiz_answers[chat_id] = {'answers': quiz['answers'], 'mcqs': quiz['mcqs']}
    (await _db(save_mistakes_from_quiz, chat_id, quiz))
    keyboard = [
        [InlineKeyboardButton("🔄 Quiz Again", callback_data=f"retake_{quiz_id}"), InlineKeyboardButton("🆕 New Quiz", callback_data=f"newq_{quiz_id}")],
        [InlineKeyboardButton("❌ Mistake Practice", callback_data=f"mistake_{quiz_id}"), InlineKeyboardButton("📸 Back to Source", callback_data=f"back_{quiz_id}")],
        [share_button(quiz_id, chat_id)],
        [InlineKeyboardButton("🌐 Atlas Website", url="https://atlascourses.com"), InlineKeyboardButton("▶️ Atlas YouTube", url="https://www.youtube.com/@atlasprep")]
    ]
    try:
        (await _db(save_result, user_id=chat_id, quiz_id=quiz_id, quiz_name=f"Quiz_{quiz_id[:6]}", total=total, right=correct, wrong=wrong, skipped=skipped, time_taken=time_taken, mark=final_mark, negative_mark=penalty))
    except Exception as e:
        log_error(f"Save result error: {e}")
    try:
        _reply_id = quiz.get('start_message_id')
        await application.bot.send_message(chat_id=chat_id, text=result_text, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN, **({'reply_to_message_id': _reply_id} if _reply_id else {}))
    except Exception as e:
        log_error(f"Send result error: {e}")
    challenge = _challenge_map.pop(chat_id, None)
    if challenge and challenge.get('quiz_id') == quiz_id:
        recv_res = {'correct': correct, 'wrong': wrong, 'mark': final_mark, 'total': total, 'time_taken': time_taken}
        asyncio.create_task(_send_challenge_comparison(chat_id, challenge['sender_id'], quiz_id, recv_res))
    (await _db(remove_active_quiz, chat_id))
    _poll_chat_map = {k: v for k, v in _poll_chat_map.items() if v != chat_id}

# ============================================================
# SECTION 19: NEW PRACTICE & MISTAKE PRACTICE — preserved
# ============================================================

async def handle_new_practice(query, user, mode: str, quiz_id: str) -> None:
    log(f"🆕 New practice: {quiz_id} mode={mode}")
    try:
        mcq_data = await get_mcq(quiz_id)
        if not mcq_data:
            await query.message.reply_text("❌ MCQ data পাওয়া যায়নি।")
            return
        image_file_id = mcq_data.get('image_file_id')
        prompt_type = mcq_data.get('prompt_type', 'prompt_1')
        prompt_name = (await _db(get_prompt_display_name, prompt_type))
        if not image_file_id:
            await query.message.reply_text("❌ মূল ইমেজ পাওয়া যায়নি। নতুন ইমেজ পাঠান।")
            return
        wait_msg = await query.message.reply_text(
            f"🔄 **নতুন MCQ তৈরি হচ্ছে...**\n\nএকই ইমেজ থেকে নতুন ১৫টি প্রশ্ন বানানো হচ্ছে।\n📋 Same Prompt Type: {prompt_name}",
            parse_mode=ParseMode.MARKDOWN
        )
        async def _edit_np(t):
            try:
                await wait_msg.edit_text(t)
            except Exception:
                pass
        prog_task = asyncio.create_task(live_progress_task(_edit_np, "Image", total_eta=8))
        try:
            file = await application.bot.get_file(image_file_id)
            image_bytes = bytes(await file.download_as_bytearray())
        except Exception as e:
            log_error(f"Failed to download image for new practice: {e}")
            prog_task.cancel()
            await wait_msg.edit_text("❌ ইমেজ ডাউনলোড করতে সমস্যা হয়েছে।")
            return
        mcqs, error = await generate_mcq_from_image(image_bytes, prompt_type)
        prog_task.cancel()
        if error or not mcqs:
            err_msg = error or "MCQ তৈরি করতে সমস্যা হয়েছে।"
            retry_prefix = "newq_" if mode == "quiz" else "newp_"
            retry_kb = [[InlineKeyboardButton("🔄 Send Again", callback_data=f"{retry_prefix}{quiz_id}")]]
            await wait_msg.edit_text(f"❌ {err_msg}", reply_markup=InlineKeyboardMarkup(retry_kb))
            return
        random.shuffle(mcqs)
        new_mcqs = (await _db(apply_tag_exp, clean_mcq_options(mcqs[:NEW_PRACTICE_COUNT])))
        new_quiz_id = await save_mcq(user_id=user.id, mcqs=new_mcqs, source_type='image', prompt_type=prompt_type, image_file_id=image_file_id, chat_id=None, message_id=None)
        try:
            await wait_msg.delete()
        except:
            pass
        if mode == 'quiz':
            chat_id = query.message.chat_id
            quiz_state = {
                'quiz_id': new_quiz_id, 'mcqs': (await _db(apply_tag_exp, new_mcqs)), 'current_index': 0,
                'answers': {}, 'correct': 0, 'wrong': 0, 'skipped': 0, 'start_time': time.time(),
                'timer': int((await _db(get_setting, 'timer_seconds', DEFAULT_TIMER))),
                'neg_mark': abs(float((await _db(get_setting, 'negative_mark', DEFAULT_NEGATIVE_MARK)))),
                'current_poll_id': None,
            }
            (await _db(save_active_quiz, chat_id, quiz_state))
            keyboard = [[InlineKeyboardButton("▶️ Start Quiz", callback_data=f"startquiz_{new_quiz_id}")]]
            await query.message.reply_text(f"✅ {len(new_mcqs)} টি নতুন MCQ রেডি!\n\n[▶️ Start Quiz] চাপুন।", reply_markup=InlineKeyboardMarkup(keyboard))
        else:
            await handle_poll_solve(query, new_quiz_id, user)
        log(f"✅ New practice generated: {new_quiz_id}")
    except Exception as e:
        log_error(f"New practice error: {e}")
        await safe_user_reply(query.message)

async def handle_mistake_practice(query, user, chat_id: int, quiz_id: str) -> None:
    log(f"❌ Mistake practice: {quiz_id}")
    snap = _last_quiz_answers.get(chat_id, {})
    # v4.0 FIX: use the exact mcqs+answers from the just-finished quiz (shuffled
    # order), so wrong-question detection aligns correctly by index.
    last_answers = snap.get('answers', {}) if isinstance(snap, dict) and 'answers' in snap else snap
    quiz_mcqs = snap.get('mcqs') if isinstance(snap, dict) else None
    if not last_answers:
        await query.message.reply_text("❌ আগের কুইজের ডাটা পাওয়া যায়নি। আবার একটি Quiz শেষ করুন।")
        return
    if not quiz_mcqs:
        mcq_data = await get_mcq(quiz_id)
        if not mcq_data:
            await query.message.reply_text("❌ MCQ data পাওয়া যায়নি।")
            return
        quiz_mcqs = mcq_data['mcqs']
    wrong_mcqs = []
    for idx, mcq in enumerate(quiz_mcqs):
        user_answer = last_answers.get(idx, last_answers.get(str(idx)))
        correct_answer = mcq.get('answer', 0)
        if user_answer is not None and user_answer != -1 and user_answer != correct_answer:
            clean = {k: v for k, v in mcq.items() if not k.startswith('_')}
            wrong_mcqs.append(clean)
    if not wrong_mcqs:
        await query.message.reply_text("✅ কোনো ভুল উত্তর নেই! সব সঠিক ছিল! 🎉")
        return
    random.shuffle(wrong_mcqs)
    tagged_mcqs = (await _db(apply_tag_exp, clean_mcq_options(wrong_mcqs)))
    quiz_state = {
        'quiz_id': quiz_id, 'mcqs': tagged_mcqs, 'current_index': 0,
        'answers': {}, 'correct': 0, 'wrong': 0, 'skipped': 0, 'start_time': time.time(),
        'timer': int((await _db(get_setting, 'timer_seconds', DEFAULT_TIMER))),
        'neg_mark': abs(float((await _db(get_setting, 'negative_mark', DEFAULT_NEGATIVE_MARK)))),
        'current_poll_id': None,
    }
    (await _db(save_active_quiz, chat_id, quiz_state))
    keyboard = [[InlineKeyboardButton("▶️ Start Mistake Practice", callback_data=f"startquiz_{quiz_id}")]]
    await query.message.reply_text(
        f"❌ **Mistake Practice**\n━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📝 Only Wrong Questions: {len(wrong_mcqs)}\n⏱️ Per Question: {quiz_state['timer']} sec\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\nভুল থেকে শিখুন! 💪",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

async def handle_back_to_source(query, quiz_id: str) -> None:
    """v4.0: direct main image + buttons resent + reply-jump to pinned source."""
    log(f"📸 Back to source: {quiz_id}")
    mcq_data = await get_mcq(quiz_id)
    if not mcq_data:
        await query.message.reply_text("❌ সোর্স মেসেজ পাওয়া যায়নি।")
        return
    chat_id = mcq_data.get('chat_id')
    message_id = mcq_data.get('message_id')
    if not chat_id or not message_id:
        cache = _image_cache.get(quiz_id, {})
        chat_id = cache.get('chat_id')
        message_id = cache.get('message_id')
    image_file_id = mcq_data.get('image_file_id')
    # 1) Best: resend the main source image WITH full buttons right here (direct access)
    if image_file_id:
        try:
            kb = mcq_set_keyboard(quiz_id, query.from_user.id)
            await query.message.chat.send_photo(
                photo=image_file_id,
                caption=f"📸 **আপনার মূল Source Image**\n📝 Total MCQ: {len(mcq_data.get('mcqs', []))}\n📋 Type: {(await _db(get_prompt_display_name, mcq_data.get('prompt_type','prompt_1')))}",
                reply_markup=InlineKeyboardMarkup(kb),
                parse_mode=ParseMode.MARKDOWN
            )
            return
        except Exception as e:
            log_error(f"Back-to-source direct image failed: {e}")
    # 2) Fallback: reply-jump to pinned message
    if chat_id and message_id:
        try:
            await application.bot.send_message(
                chat_id=chat_id,
                text="📸 **Back to Source**\n\nউপরের reply করা মেসেজটিতে tap করুন — সরাসরি আপনার Source এ পৌঁছে যাবেন! 🚀",
                reply_to_message_id=message_id,
                parse_mode=ParseMode.MARKDOWN
            )
            return
        except Exception as e:
            log_error(f"Back-to-source reply failed: {e}")
    await query.message.reply_text("📸 **Back to Source**\n\nউপরে স্ক্রল করে Pinned মেসেজটি দেখুন। 📌", parse_mode=ParseMode.MARKDOWN)

# ============================================================
# SECTION 20: PROMPT MANAGEMENT HANDLERS — preserved
# ============================================================

_prompt_edit_state: Dict[int, str] = {}

async def handle_prompt_edit_start(query, prompt_key: str) -> None:
    user_id = query.from_user.id
    if not is_admin(user_id):
        await query.message.reply_text("❌ Unauthorized")
        return
    prompts = (await _db(get_prompts_from_db))
    prompt_data = prompts.get(prompt_key, PROMPT_MAP.get(prompt_key, {}))
    prompt_name = prompt_data.get('name', prompt_key)
    prompt_text = prompt_data.get('text', '')
    _prompt_edit_state[user_id] = prompt_key
    await query.message.reply_text(
        f"✏️ **Edit Prompt: {prompt_name}**\n━━━━━━━━━━━━━━━━━━━━━━\n\n**Current Prompt:**\n```\n{prompt_text[:500]}...\n```\n\n📝 নতুন Prompt টেক্সট পাঠান:",
        parse_mode=ParseMode.MARKDOWN
    )

async def handle_prompt_view(query, prompt_key: str) -> None:
    user_id = query.from_user.id
    if not is_admin(user_id):
        await query.message.reply_text("❌ Unauthorized")
        return
    prompts = (await _db(get_prompts_from_db))
    prompt_data = prompts.get(prompt_key, PROMPT_MAP.get(prompt_key, {}))
    prompt_name = prompt_data.get('name', prompt_key)
    prompt_text = prompt_data.get('text', 'N/A')
    if len(prompt_text) > 3500:
        prompt_text = prompt_text[:3500] + "\n\n... (truncated)"
    await query.message.reply_text(f"📝 **{prompt_name}**\n━━━━━━━━━━━━━━━━━━━━━━\n\n```\n{prompt_text}\n```", parse_mode=ParseMode.MARKDOWN)

async def handle_prompt_add(query) -> None:
    user_id = query.from_user.id
    if not is_admin(user_id):
        await query.message.reply_text("❌ Unauthorized")
        return
    _prompt_edit_state[user_id] = 'new_prompt'
    await query.message.reply_text(
        "➕ **Add New Prompt**\n━━━━━━━━━━━━━━━━━━━━━━\n\nFormat:\nLine 1: Prompt Key (e.g., prompt_custom)\nLine 2: Display Name (e.g., Custom MCQ)\nLine 3+: Full Prompt Text\n\n```\nprompt_custom\nCustom MCQ\nYour full prompt text here...\n```",
        parse_mode=ParseMode.MARKDOWN
    )

async def handle_broadcast_confirm(query, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = query.from_user.id
    if not is_admin(user_id):
        await query.message.reply_text("❌ Unauthorized")
        return
    replied_msg = context.user_data.get('broadcast_msg')
    users = context.user_data.get('broadcast_users', [])
    if not replied_msg or not users:
        await query.message.edit_text("❌ Broadcast data expired। আবার চেষ্টা করুন।")
        return
    await query.message.edit_text(f"📨 পাঠানো শুরু... 0/{len(users)}")
    success = 0
    failed = 0
    for i, user in enumerate(users):
        try:
            target_id = user['user_id']
            if replied_msg.photo:
                await application.bot.send_photo(chat_id=target_id, photo=replied_msg.photo[-1].file_id, caption=replied_msg.caption or "")
            elif replied_msg.text:
                await application.bot.send_message(chat_id=target_id, text=replied_msg.text)
            elif replied_msg.document:
                await application.bot.send_document(chat_id=target_id, document=replied_msg.document.file_id, caption=replied_msg.caption or "")
            else:
                failed += 1
                continue
            success += 1
            if (i + 1) % 10 == 0:
                try:
                    await query.message.edit_text(f"📨 পাঠানো হচ্ছে... {success}/{len(users)}")
                except:
                    pass
            await asyncio.sleep(0.05)
        except Forbidden:
            failed += 1
            continue
        except Exception as e:
            log_error(f"Broadcast to {user['user_id']} failed: {e}")
            failed += 1
            continue
    context.user_data.pop('broadcast_msg', None)
    context.user_data.pop('broadcast_users', None)
    await query.message.edit_text(
        f"📨 **Broadcast Complete!**\n━━━━━━━━━━━━━━━━━━━━━━\n✅ Success: {success}\n❌ Failed: {failed}\n👥 Total: {len(users)}\n━━━━━━━━━━━━━━━━━━━━━━",
        parse_mode=ParseMode.MARKDOWN
    )
    log(f"📨 Broadcast done: {success}/{len(users)}")

# ============================================================
# SECTION 21: TEXT HANDLER FOR PROMPT EDITS — preserved
# ============================================================

async def handle_prompt_edit_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if user_id not in _prompt_edit_state:
        return
    prompt_key = _prompt_edit_state.pop(user_id)
    text = update.message.text
    if prompt_key == 'new_prompt':
        lines = text.strip().split('\n')
        if len(lines) < 3:
            await update.message.reply_text("❌ Format: Line1=Key, Line2=Name, Line3+=Prompt Text")
            return
        new_key = lines[0].strip()
        new_name = lines[1].strip()
        new_text = '\n'.join(lines[2:])
        (await _db(update_prompt_in_db, new_key, new_name, new_text))
        await update.message.reply_text(f"✅ New prompt **{new_name}** added!\nKey: `{new_key}`", parse_mode=ParseMode.MARKDOWN)
        log(f"📝 New prompt added: {new_key}")
    else:
        prompts = (await _db(get_prompts_from_db))
        prompt_data = prompts.get(prompt_key, PROMPT_MAP.get(prompt_key, {}))
        prompt_name = prompt_data.get('name', prompt_key)
        (await _db(update_prompt_in_db, prompt_key, prompt_name, text))
        await update.message.reply_text(f"✅ Prompt **{prompt_name}** updated!", parse_mode=ParseMode.MARKDOWN)
        log(f"📝 Prompt updated: {prompt_key}")
    raise ApplicationHandlerStop

# ============================================================
# SECTION 21B: v3.0 FEATURES (preserved) + v4.0 additions
# Pomodoro | Progress | Revision | Report | Random | Class | Premium PDF
# Pending-input router (incl. bmexam_count, gpa) | /keys | schedulers
# ============================================================

POMODORO_IMAGE_PATH = "pomodoro.png"

def _generate_pomodoro_image() -> BytesIO:
    img = Image.new('RGB', (800, 400), color=(20, 20, 50))
    draw = ImageDraw.Draw(img)
    try:
        draw.rounded_rectangle([20, 20, 780, 380], radius=30, fill=(30, 30, 70), outline=(100, 100, 200), width=2)
    except AttributeError:
        draw.rectangle([20, 20, 780, 380], fill=(30, 30, 70), outline=(100, 100, 200), width=2)
    draw.ellipse([320, 30, 480, 190], fill=(220, 50, 50), outline=(180, 30, 30), width=3)
    draw.ellipse([370, 20, 430, 45], fill=(50, 160, 50))
    draw.ellipse([355, 65, 445, 155], fill=(240, 70, 70))
    try:
        font_large = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 48)
        font_small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
        font_emoji = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
    except Exception:
        font_large = ImageFont.load_default()
        font_small = font_large
        font_emoji = font_large
    draw.text((400, 230), "ATLAS", fill=(255, 255, 255), font=font_large, anchor="mm")
    draw.text((400, 280), "Pomodoro Study Timer", fill=(180, 180, 220), font=font_small, anchor="mm")
    draw.text((400, 320), "Focus  |  Study  |  Achieve", fill=(120, 120, 180), font=font_emoji, anchor="mm")
    draw.text((400, 360), "atlascourses.com", fill=(100, 100, 160), font=font_emoji, anchor="mm")
    buf = BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return buf
HADITHS = [
    "🕌 রাসূলুল্লাহ ﷺ বলেছেন: “যে ব্যক্তি জ্ঞান অন্বেষণে কোনো পথ অবলম্বন করে, আল্লাহ তার জন্য জান্নাতের পথ সহজ করে দেন।” [সহীহ মুসলিম]",
    "🕌 রাসূলুল্লাহ ﷺ বলেছেন: “জ্ঞান অর্জন করা প্রত্যেক মুসলিমের উপর ফরজ।” [ইবনে মাজাহ]",
    "🕌 রাসূলুল্লাহ ﷺ বলেছেন: “দুটি নিয়ামত এমন আছে যাতে অনেক মানুষ ধোঁকায় আছে — সুস্থতা ও অবসর সময়।” [সহীহ বুখারী]",
]
POMO_MOTIVATION = ["🚀 Let's go!", "🔥 Keep going!", "💪 You're doing great!", "⚡ প্রায় অর্ধেক শেষ!", "🌟 দারুণ চলছে!", "🏁 প্রায় শেষ, হাল ছেড়ো না!"]

_pomodoro_sessions: Dict[int, Dict] = {}
_pending_input: Dict[int, Dict] = {}

POMODORO_CAPTION = """🎯 **ATLAS Pomodoro Timer**
━━━━━━━━━━━━━━━━━━━━━━

✅ একটা timer select করো!

📖 Work সময়ে পড়বে
☕ Break সময়ে বিশ্রাম নেবে

💡 সময় ধরে Smartly পড়ো!
🚀 আশা করি পড়ায় গতি ফিরবে"""

async def cmd_timer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    log(f"🍅 /timer from {user['user_id']}")
    keyboard = [
        [InlineKeyboardButton("⏱️ 15 মিনিট", callback_data="pomo_15"), InlineKeyboardButton("🍅 25 মিনিট", callback_data="pomo_25")],
        [InlineKeyboardButton("📖 40 মিনিট", callback_data="pomo_40"), InlineKeyboardButton("🔥 60 মিনিট", callback_data="pomo_60")],
        [InlineKeyboardButton("⚙️ Custom", callback_data="pomo_custom")],
    ]
    try:
        if os.path.exists(POMODORO_IMAGE_PATH):
            with open(POMODORO_IMAGE_PATH, 'rb') as f:
                pomo_img = BytesIO(f.read())
            pomo_img.name = "pomodoro.png"
        else:
            pomo_img = _generate_pomodoro_image()
        await update.message.reply_photo(photo=pomo_img, caption=POMODORO_CAPTION, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)
    except Exception as e:
        log_error(f"Pomodoro image error, fallback to text: {e}")
        await update.message.reply_text(POMODORO_CAPTION, reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN)

def _pomo_text(first_name: str, total_sec: int, left_sec: int, paused: bool) -> str:
    done = total_sec - left_sec
    pct = min(100, int(done / total_sec * 100)) if total_sec else 0
    bar_len = 12
    filled = int(round(bar_len * pct / 100))
    bar = "▰" * filled + "▱" * (bar_len - filled)
    mins, secs = left_sec // 60, left_sec % 60
    motiv = POMO_MOTIVATION[min(len(POMO_MOTIVATION) - 1, int(pct / 100 * len(POMO_MOTIVATION)))]
    status = "⏸️ Timer Paused — বিশ্রাম চলছে" if paused else "📖 পড়ার সময় চলছে..."
    return (
        f"🌟 **ATLAS Pomodoro Timer** 🌟\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{status}\n\n"
        f"{bar} {pct}%\n"
        f"{motiv} {pct}%\n\n"
        f"🌱 বাকি সময়: {mins} মিনিট {secs} সেকেন্ড\n\n"
        f"🚀 সেরা গাইডলাইনে গোছানো প্রস্তুতি - এটলাস"
    )

def _pomo_keyboard(paused: bool):
    if paused:
        return InlineKeyboardMarkup([[InlineKeyboardButton("▶️ আবার শুরু", callback_data="pomo_resume"), InlineKeyboardButton("⏹️ বন্ধ করো", callback_data="pomo_stop")]])
    return InlineKeyboardMarkup([[InlineKeyboardButton("⏸️ থামাও", callback_data="pomo_pause"), InlineKeyboardButton("⏹️ বন্ধ করো", callback_data="pomo_stop")]])

async def start_pomodoro(chat_id: int, first_name: str, minutes: int) -> None:
    old = _pomodoro_sessions.pop(chat_id, None)
    if old and old.get('task') and not old['task'].done():
        old['task'].cancel()
    total = minutes * 60
    ayat = get_ayat(None)
    hadith = random.choice(HADITHS)
    msg = await application.bot.send_message(
        chat_id=chat_id,
        text=_pomo_text(first_name, total, total, False) + f"\n\n🔗 **আজকের আয়াত:**\n{ayat}\n\n🔗 **আজকের হাদিস:**\n{hadith}",
        reply_markup=_pomo_keyboard(False), parse_mode=ParseMode.MARKDOWN
    )
    sess = {'total': total, 'left': total, 'paused': False, 'msg_id': msg.message_id,
            'first_name': first_name, 'ayat': ayat, 'hadith': hadith, 'task': None,
            'last_render': total}
    sess['task'] = asyncio.create_task(_pomodoro_loop(chat_id))
    _pomodoro_sessions[chat_id] = sess
    log(f"🍅 Pomodoro started: {minutes}m chat={chat_id}")

async def _pomodoro_edit(chat_id: int) -> None:
    sess = _pomodoro_sessions.get(chat_id)
    if not sess:
        return
    text = _pomo_text(sess['first_name'], sess['total'], sess['left'], sess['paused'])
    text += f"\n\n🔗 **আজকের আয়াত:**\n{sess['ayat']}\n\n🔗 **আজকের হাদিস:**\n{sess['hadith']}"
    try:
        await application.bot.edit_message_text(chat_id=chat_id, message_id=sess['msg_id'], text=text,
                                                reply_markup=_pomo_keyboard(sess['paused']), parse_mode=ParseMode.MARKDOWN)
    except Exception:
        pass

async def _pomodoro_loop(chat_id: int) -> None:
    """v4.0 FIX: ticks every 1 second so countdown decreases smoothly (1s steps).
    Telegram edit rate-limit respected by editing the message only every ~5s,
    but the countdown value itself decrements by 1s continuously."""
    try:
        last_edit = 0
        while True:
            await asyncio.sleep(1)
            sess = _pomodoro_sessions.get(chat_id)
            if not sess:
                return
            if not sess['paused']:
                sess['left'] = max(0, sess['left'] - 1)
            if sess['left'] <= 0:
                await _pomodoro_finish(chat_id)
                return
            last_edit += 1
            # edit message every 5s (rate-limit safe) OR on last 10s every 2s for smooth feel
            interval = 2 if sess['left'] <= 10 else 5
            if last_edit >= interval:
                last_edit = 0
                await _pomodoro_edit(chat_id)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log_error(f"Pomodoro loop error: {e}")

async def _pomodoro_finish(chat_id: int) -> None:
    sess = _pomodoro_sessions.pop(chat_id, None)
    if not sess:
        return
    keyboard = [
        [InlineKeyboardButton("✅ Yes, 100%", callback_data="pomofb_yes100")],
        [InlineKeyboardButton("🟡 Yes, Not 100%", callback_data="pomofb_yesnot")],
        [InlineKeyboardButton("❌ No", callback_data="pomofb_no")],
    ]
    try:
        await application.bot.send_message(
            chat_id=chat_id,
            text=f"শুভকামনা প্রিয় {sess['first_name']}... 🙌\n\nতোমার টাইম শেষ হয়েছে। যে উদ্দেশ্যে টাইম সেট করেছিলে কাজটি কি শেষ হয়েছে?",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
    except Exception as e:
        log_error(f"Pomodoro finish msg error: {e}")

POMO_FEEDBACK = {
    'yes100': "🏆 **মাশাআল্লাহ! অসাধারণ!** 🎉\n\nতুমি প্রমাণ করলে তুমি পারো! এই consistency টা ধরে রাখো — সাফল্য তোমার হাতের নাগালে।\n\n💡 একটা ছোটো break নিয়ে আবার /timer দিয়ে পরের সেশন শুরু করো! 🚀",
    'yesnot': "👏 **Good job! এগিয়ে যাচ্ছো!**\n\nশেষ হয়নি তাতে কি? অর্ধেক কাজ হয়ে যাওয়াও একটা জয়। পরের সেশনে বাকিটা শেষ করে ফেলো!\n\n💡 Tips: পরেরবার একটু বড় timer নাও — /timer 🍅",
    'no': "🌱 **সমস্যা নেই, হাল ছেড়ো না!**\n\nশুরুটাই আসল। বসেছিলে — এটাই অনেকের চেয়ে এগিয়ে। এখন distraction গুলো সরিয়ে আবার বসো।\n\n💪 ছোটো করে শুরু করো — 15 মিনিটের timer দিয়ে দেখো: /timer",
}

async def handle_pomodoro_callback(query, data: str) -> None:
    chat_id = query.message.chat_id
    user = query.from_user
    if data == "pomo_custom":
        _pending_input[user.id] = {'type': 'pomo_custom'}
        await query.message.reply_text("⚙️ কত মিনিটের timer চাও? সংখ্যা লিখো (যেমন: 30)")
        return
    if data in ("pomo_15", "pomo_25", "pomo_40", "pomo_60"):
        await start_pomodoro(chat_id, user.first_name or "User", int(data.split("_")[1]))
        return
    sess = _pomodoro_sessions.get(chat_id)
    if data == "pomo_pause":
        if sess:
            sess['paused'] = True
            await _pomodoro_edit(chat_id)
        return
    if data == "pomo_resume":
        if sess:
            sess['paused'] = False
            await _pomodoro_edit(chat_id)
        return
    if data == "pomo_stop":
        old = _pomodoro_sessions.pop(chat_id, None)
        if old and old.get('task') and not old['task'].done():
            old['task'].cancel()
        await query.message.reply_text("⏹️ Timer বন্ধ করা হয়েছে। আবার শুরু করতে: /timer")
        return
    if data.startswith("pomofb_"):
        fb = POMO_FEEDBACK.get(data.replace("pomofb_", ""), "")
        if fb:
            await query.message.reply_text(fb, parse_mode=ParseMode.MARKDOWN)

# ------------------------------------------------------------
# MISTAKES PERSISTENCE (for /revision) — preserved
# ------------------------------------------------------------

def save_mistakes_from_quiz(user_id: int, quiz: Dict) -> None:
    try:
        client = get_supabase()
        rows = []
        now = datetime.now(BD_TZ).isoformat()
        for idx, mcq in enumerate(quiz.get('mcqs', [])):
            ans = quiz.get('answers', {}).get(idx, quiz.get('answers', {}).get(str(idx)))
            if ans is None:
                continue
            correct = mcq.get('answer', 0)
            clean = {k: v for k, v in mcq.items() if not k.startswith('_')}
            if ans == -1:
                rows.append({'user_id': user_id, 'quiz_id': quiz.get('quiz_id', ''), 'question_data': json.dumps(clean, ensure_ascii=False), 'status': 'skip', 'created_at': now})
            elif ans != correct:
                rows.append({'user_id': user_id, 'quiz_id': quiz.get('quiz_id', ''), 'question_data': json.dumps(clean, ensure_ascii=False), 'status': 'wrong', 'created_at': now})
        if rows:
            client.table('mistakes').insert(rows).execute()
            for r in rows:
                mirror_insert('mistakes', r)
            log(f"💾 Mistakes saved: {len(rows)} for user {user_id}")
    except Exception as e:
        log_error(f"save_mistakes_from_quiz error: {e}")

def get_mistake_mcqs(user_id: int, statuses: List[str]) -> List[Dict]:
    try:
        client = get_supabase()
        result = client.table('mistakes').select('question_data,status').eq('user_id', user_id).in_('status', statuses).order('created_at', desc=True).limit(500).execute()
        rows = result.data
        if not rows:
            bk = get_supabase_backup()
            if bk:
                result = bk.table('mistakes').select('question_data,status').eq('user_id', user_id).in_('status', statuses).order('created_at', desc=True).limit(500).execute()
                rows = result.data
        mcqs, seen = [], set()
        for row in (rows or []):
            q = json.loads(row['question_data']) if isinstance(row['question_data'], str) else row['question_data']
            key = q.get('question', '')[:120]
            if key and key not in seen:
                seen.add(key)
                mcqs.append(q)
        return mcqs
    except Exception as e:
        log_error(f"get_mistake_mcqs error: {e}")
        return []

def get_all_user_mcq_pool(user_id: int) -> List[Dict]:
    pool, seen = [], set()
    for mset in get_user_mcqs(user_id):
        for q in mset.get('mcqs', []):
            key = q.get('question', '')[:120]
            if key and key not in seen:
                seen.add(key)
                pool.append(q)
    return pool

# ------------------------------------------------------------
# /revision — preserved
# ------------------------------------------------------------

REVISION_LABELS = {'all': '📚 All MCQ', 'mistake': '❌ Mistake Practice', 'special': '⭐ Special Practice', 'random': '🎲 Random'}

async def cmd_revision(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    log(f"🔁 /revision from {user['user_id']}")
    keyboard = [
        [InlineKeyboardButton("📚 All MCQ", callback_data="rev_all")],
        [InlineKeyboardButton("❌ Mistake Practice (Only Wrong)", callback_data="rev_mistake")],
        [InlineKeyboardButton("⭐ Special Practice (Wrong + Skip)", callback_data="rev_special")],
    ]
    await update.message.reply_text(
        f"🌟 **Welcome to Revision Mood, {user['first_name']}!**\n━━━━━━━━━━━━━━━━━━━━━━\n\nএই অব্দি আগের বানানো সকল MCQ গুলো নিয়ে ঝালাই হয়ে যাক! 💪",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

async def handle_revision_mode(query, mode: str) -> None:
    user_id = query.from_user.id
    if mode == 'all':
        pool = (await _db(get_all_user_mcq_pool, user_id))
    elif mode == 'mistake':
        pool = (await _db(get_mistake_mcqs, user_id, ['wrong']))
    else:
        pool = (await _db(get_mistake_mcqs, user_id, ['wrong', 'skip']))
    if not pool:
        await query.message.reply_text("📭 এই ক্যাটাগরিতে কোনো MCQ নেই। আগে কিছু practice করুন!")
        return
    _pending_input[user_id] = {'type': 'rev_count', 'mode': mode}
    await query.message.reply_text(
        f"{REVISION_LABELS[mode]}\n📦 Total MCQ আছে: **{len(pool)}** টি\n\nএখান থেকে কয়টা MCQ practice করতে চান?\nসংখ্যা লিখুন (যেমন: 2/5/8)\nসব practice করতে চাইলে \"All\" লিখুন",
        parse_mode=ParseMode.MARKDOWN
    )

async def _start_practice_set(message, user, mode: str, count_text: str, mcqs_override: List[Dict] = None) -> None:
    """Shared by /revision, /random, /bmexam: builds saved MCQ set + Quiz/Poll/Web Exam."""
    user_id = user.id if hasattr(user, 'id') else user['user_id']
    first_name = getattr(user, 'first_name', None) or (user.get('first_name') if isinstance(user, dict) else 'User') or 'User'
    if mcqs_override is not None:
        pool = mcqs_override
    elif mode == 'all':
        pool = (await _db(get_all_user_mcq_pool, user_id))
    elif mode == 'mistake':
        pool = (await _db(get_mistake_mcqs, user_id, ['wrong']))
    elif mode == 'special':
        pool = (await _db(get_mistake_mcqs, user_id, ['wrong', 'skip']))
    elif mode == 'bookmark':
        pool = (await _db(get_all_bookmarks, user_id))
    else:
        pool = (await _db(get_all_user_mcq_pool, user_id))
    if not pool:
        await message.reply_text("📭 কোনো MCQ পাওয়া যায়নি।")
        return
    ct = count_text.strip().lower()
    if ct == 'all':
        count = len(pool)
    else:
        try:
            count = max(1, min(len(pool), int(re.sub(r'[^0-9]', '', ct) or '0')))
        except Exception:
            count = 0
    if count <= 0:
        await message.reply_text("❌ সঠিক সংখ্যা লিখুন অথবা \"All\" লিখুন।")
        return
    random.shuffle(pool)
    selected = (await _db(apply_tag_exp, clean_mcq_options(pool[:count])))
    src = {'random': 'random', 'bookmark': 'bookmark_exam'}.get(mode, f'revision_{mode}')
    quiz_id = await save_mcq(user_id=user_id, mcqs=selected, source_type=src, prompt_type='prompt_1', image_file_id=None, chat_id=None, message_id=None)
    label = REVISION_LABELS.get(mode, '🔖 Bookmark Exam' if mode == 'bookmark' else mode)
    emoji = "🚀" if mode in ('random', 'bookmark') else "⚡"
    keyboard = [
        [InlineKeyboardButton("📝 Quiz Solve", callback_data=f"quiz_{quiz_id}"), InlineKeyboardButton("📊 Poll Solve", callback_data=f"poll_{quiz_id}")],
        [InlineKeyboardButton("🌐 Website Exam", url=f"{RENDER_URL}/exam/{quiz_id}?uid={user_id}")],
        [share_button(quiz_id, user_id)],
    ]
    await message.reply_text(
        f"{emoji} **Type:** {label}\n🔗 **MCQ:** {len(selected)}\n\n🚀 Are you ready, Dear {first_name}?",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

# ------------------------------------------------------------
# /random — preserved
# ------------------------------------------------------------

async def cmd_random(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    log(f"🎲 /random from {user['user_id']}")
    pool = (await _db(get_all_user_mcq_pool, user['user_id']))
    if not pool:
        await update.message.reply_text("📭 আপনার কোনো সংরক্ষিত MCQ নেই। আগে Image/Text পাঠিয়ে MCQ বানান!")
        return
    _pending_input[user['user_id']] = {'type': 'rand_count'}
    await update.message.reply_text(
        f"🎲 **Random Practice!**\n📦 আপনার মোট MCQ: **{len(pool)}** টি\n\nকয়টা MCQ practice করতে চান? সংখ্যা লিখুন (অথবা \"All\")",
        parse_mode=ParseMode.MARKDOWN
    )

# ------------------------------------------------------------
# /progress — preserved
# ------------------------------------------------------------

def build_progress_chart(results: List[Dict]) -> Optional[bytes]:
    try:
        from PIL import ImageDraw
        data = list(reversed(results[:10]))
        W, H, PAD = 900, 480, 60
        img = Image.new('RGB', (W, H), (16, 18, 38))
        d = ImageDraw.Draw(img)
        d.text((PAD, 18), "ATLAS Progress  -  Last Practices (%)", fill=(180, 180, 255))
        chart_h = H - 2 * PAD - 20
        base_y = H - PAD
        n = max(1, len(data))
        bw = max(20, int((W - 2 * PAD) / n * 0.55))
        gap = int((W - 2 * PAD) / n)
        for gy in range(0, 101, 25):
            y = base_y - int(chart_h * gy / 100)
            d.line([(PAD, y), (W - PAD, y)], fill=(40, 44, 80))
            d.text((10, y - 7), f"{gy}", fill=(120, 120, 170))
        for i, r in enumerate(data):
            total = r.get('total', 1) or 1
            pct = max(0, min(100, (r.get('correct', 0) / total) * 100))
            x = PAD + i * gap + (gap - bw) // 2
            y = base_y - int(chart_h * pct / 100)
            color = (76, 217, 130) if pct >= 75 else (255, 196, 61) if pct >= 50 else (255, 95, 95)
            d.rectangle([x, y, x + bw, base_y], fill=color)
            d.text((x, y - 18), f"{int(pct)}%", fill=(230, 230, 255))
            d.text((x, base_y + 8), str(r.get('created_at', ''))[5:10], fill=(150, 150, 200))
        buf = BytesIO()
        img.save(buf, format='PNG')
        return buf.getvalue()
    except Exception as e:
        log_error(f"build_progress_chart error: {e}")
        return None

async def cmd_progress(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    user_id = user['user_id']
    log(f"📊 /progress from {user_id}")
    results = (await _db(get_user_results, user_id, limit=50))
    udata = (await _db(get_user, user_id)) or {}
    if not results:
        await update.message.reply_text("📭 এখনো কোনো Quiz result জমা হয়নি। আগে কিছু practice করুন!")
        return
    total_attempts = len(results)
    total_q = sum(r.get('total', 0) for r in results)
    total_right = sum(r.get('correct', 0) for r in results)
    total_wrong = sum(r.get('wrong', 0) for r in results)
    total_skip = sum(r.get('skipped', 0) for r in results)
    avg = (total_right / total_q * 100) if total_q else 0
    recent5 = results[:5]
    recent_avg = (sum(r.get('correct', 0) for r in recent5) / max(1, sum(r.get('total', 0) for r in recent5))) * 100
    trend = "📈 উন্নতি হচ্ছে!" if recent_avg >= avg else "📉 একটু নেমেছে — আরো ফোকাস!"
    best = max(results, key=lambda r: (r.get('correct', 0) / max(1, r.get('total', 1))))
    best_pct = best.get('correct', 0) / max(1, best.get('total', 1)) * 100
    text = (
        f"📊 **{user['first_name']} এর Progress Report**\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 Total Practice: **{total_attempts}** বার\n"
        f"📝 Total Question: **{total_q}**\n"
        f"✅ Right: **{total_right}** | ❌ Wrong: **{total_wrong}** | ⏭️ Skip: **{total_skip}**\n"
        f"📈 Overall Accuracy: **{avg:.1f}%**\n"
        f"🔥 Recent 5 Avg: **{recent_avg:.1f}%** — {trend}\n"
        f"🏆 Best Score: **{best_pct:.0f}%** ({str(best.get('created_at',''))[:10]})\n"
        f"📚 Lifetime Practice Count: **{udata.get('practice_count', 0)}**\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"{get_feedback(avg)}\n\n{get_ayat(avg)}"
    )
    chart = build_progress_chart(results)
    if chart:
        try:
            await update.message.reply_photo(photo=chart, caption=text, parse_mode=ParseMode.MARKDOWN)
            return
        except Exception as e:
            log_error(f"Progress chart send failed: {e}")
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)

# ------------------------------------------------------------
# /report — preserved
# ------------------------------------------------------------

async def cmd_report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    user_id = user['user_id']
    log(f"📈 /report from {user_id}")
    udata = (await _db(get_user, user_id)) or {}
    practiced = udata.get('practice_count', 0)
    limit = udata.get('daily_limit', DEFAULT_DAILY_LIMIT)
    try:
        created = udata.get('created_at') or udata.get('last_reset')
        days_active = max(1, (datetime.now(BD_TZ).date() - datetime.fromisoformat(str(created)[:10]).date()).days + 1)
    except Exception:
        days_active = 1
    opportunity = days_active * limit
    keyboard = [
        [InlineKeyboardButton("📅 ৩ দিন", callback_data="rep_3"), InlineKeyboardButton("📅 ৭ দিন", callback_data="rep_7")],
        [InlineKeyboardButton("📅 ১৫ দিন", callback_data="rep_15"), InlineKeyboardButton("📅 ৩০ দিন", callback_data="rep_30")],
    ]
    await update.message.reply_text(
        f"📈 **তোমার বিগত দিনগুলোর সকল report জমা আছে।**\nReport দেখে নিজের অবস্থা যাচাই করো!\n━━━━━━━━━━━━━━━━━━━━━━\n\n✅ এই অব্দি যতবার practice করেছ: **{practiced}** বার\n📊 যতবার করার সুযোগ ছিল: **~{opportunity}** বার\n\n🔗 বিগত কত দিনের Report দেখতে চাও?",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

async def handle_report_days(query, days: int) -> None:
    user_id = query.from_user.id
    try:
        client = get_supabase()
        cutoff = (datetime.now(BD_TZ) - timedelta(days=days)).isoformat()
        result = client.table('results').select('*').eq('user_id', user_id).gte('created_at', cutoff).order('created_at', desc=True).limit(60).execute()
        rows = result.data or []
    except Exception as e:
        log_error(f"report query error: {e}")
        rows = []
    if not rows:
        await query.message.reply_text(f"📭 বিগত {days} দিনে কোনো practice record নেই।")
        return
    text = f"📈 **বিগত {days} দিনের Report** ({len(rows)} টি practice)\n━━━━━━━━━━━━━━━━━━━━━━\n\n"
    for i, r in enumerate(rows[:25], 1):
        ts = str(r.get('created_at', ''))
        date_part, time_part = ts[:10], ts[11:16]
        total = r.get('total', 0)
        pct = (r.get('correct', 0) / max(1, total)) * 100
        text += f"{i}. 📅 {date_part} 🕒 {time_part}\n   ✅ {r.get('correct',0)} | ❌ {r.get('wrong',0)} | ⏭️ {r.get('skipped',0)} | 🎯 {pct:.0f}% | Mark: {r.get('mark',0)}\n"
    if len(rows) > 25:
        text += f"\n... আরো {len(rows)-25} টি record"
    total_q = sum(r.get('total', 0) for r in rows)
    total_r = sum(r.get('correct', 0) for r in rows)
    avg = (total_r / total_q * 100) if total_q else 0
    text += f"\n━━━━━━━━━━━━━━━━━━━━━━\n📊 **{days} দিনের Avg Accuracy: {avg:.1f}%**\n\n{get_feedback(avg)}"
    await query.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)

# ------------------------------------------------------------
# /class — preserved
# ------------------------------------------------------------

def get_classes() -> List[Dict]:
    try:
        client = get_supabase()
        result = client.table('classes').select('*').order('id', desc=False).execute()
        return result.data or []
    except Exception as e:
        log_error(f"get_classes error: {e}")
        return []

async def cmd_class(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    user_id = user['user_id']
    log(f"🎓 /class from {user_id}")
    if is_admin(user_id) and context.args and context.args[0].lower() == 'add':
        _pending_input[user_id] = {'type': 'class_add'}
        await update.message.reply_text(
            "➕ **Add Class**\n\nFormat (এক লাইনে, | দিয়ে আলাদা):\n`Subject Name | Chapter Name | YouTube Link`\n\nযেমন:\n`Biology | Chapter 1 | https://youtube.com/watch?v=xxxx`",
            parse_mode=ParseMode.MARKDOWN
        )
        return
    rows = (await _db(get_classes))
    if not rows:
        msg = "📭 এখনো কোনো class add করা হয়নি।"
        if is_admin(user_id):
            msg += "\n\n🔧 Add করতে: `/class add`"
        await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)
        return
    subjects = []
    for r in rows:
        if r['subject'] not in subjects:
            subjects.append(r['subject'])
    keyboard = [[InlineKeyboardButton(f"📘 {sub}", callback_data=f"cls_s_{i}")] for i, sub in enumerate(subjects)]
    context.bot_data['class_subjects'] = subjects
    extra = "\n\n🔧 Admin: `/class add` দিয়ে নতুন class যোগ করুন" if is_admin(user_id) else ""
    await update.message.reply_text(
        f"🚀 **এটলাসের সকল ফ্রী ক্লাস করতে তোমাকে স্বাগতম প্রিয় শিক্ষার্থী {user['first_name']}!**\n\n📚 Subject সিলেক্ট করো:{extra}",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

async def handle_class_subject(query, idx: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    subjects = context.bot_data.get('class_subjects', [])
    if idx >= len(subjects):
        await query.message.reply_text("❌ Subject পাওয়া যায়নি। আবার /class দিন।")
        return
    subject = subjects[idx]
    rows = [r for r in (await _db(get_classes)) if r['subject'] == subject]
    keyboard = [[InlineKeyboardButton(f"▶️ {r['chapter']}", url=r['link'])] for r in rows]
    await query.message.reply_text(
        f"📘 **{subject}**\n\n👇 Chapter এ click করলেই YouTube এ class শুরু হবে:",
        reply_markup=InlineKeyboardMarkup(keyboard), parse_mode=ParseMode.MARKDOWN
    )

# ------------------------------------------------------------
# Premium PDF (calls exam_server /api/premium-pdf) — preserved
# ------------------------------------------------------------

async def handle_premium_pdf(query, quiz_id: str) -> None:
    if not PDF_FEATURES_ENABLED:
        await _pdf_off(query)
        return
    log(f"💎 Premium PDF: {quiz_id}")
    mcq_data = await get_mcq(quiz_id)
    if not mcq_data:
        await query.message.reply_text("❌ MCQ data পাওয়া যায়নি।")
        return
    wait_msg = await query.message.reply_text("💎 Premium PDF তৈরি হচ্ছে...")
    async def _edit_ppdf(t):
        try:
            await wait_msg.edit_text(t)
        except Exception:
            pass
    ppdf_prog = asyncio.create_task(live_progress_task(_edit_ppdf, "💎 Premium", total_eta=15, verb="PDF তৈরি হচ্ছে"))
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            resp = await client.get(f"{PUBLIC_BASE_URL}/api/premium-pdf/{quiz_id}")
            ppdf_prog.cancel()
            ct = resp.headers.get("content-type", "")
            if resp.status_code == 200 and "pdf" in ct:
                pdf_bytes = resp.content
            else:
                try:
                    j = resp.json()
                    reason = j.get("message") or j.get("reason") or f"status {resp.status_code}"
                except Exception:
                    reason = f"status {resp.status_code}, non-JSON response"
                raise Exception(f"PDF API failed: {reason}")
        pdf_file = BytesIO(pdf_bytes)
        pdf_file.name = f"ATLAS_Practice_Sheet_{quiz_id[:6]}.pdf"
        await query.message.chat.send_document(
            document=pdf_file,
            caption="💎 **ATLAS Practice Sheet (Premium PDF)**\n🚀 সেরা গাইডলাইনে গোছানো প্রস্তুতি - এটলাস",
            parse_mode=ParseMode.MARKDOWN
        )
        try:
            await wait_msg.delete()
        except Exception:
            pass
    except Exception as e:
        log_error(f"Premium PDF error: {e}")
        try:
            ppdf_prog.cancel()
        except Exception:
            pass
        try:
            await wait_msg.edit_text(f"❌ Premium PDF তৈরি করা যায়নি\n📋 কারণ: {str(e)[:200]}")
        except Exception:
            pass

# ------------------------------------------------------------
# ------------------------------------------------------------

async def cmd_speed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    await update.message.reply_text(AI_OFF_MSG)





# ------------------------------------------------------------
# v4.0: PENDING INPUT ROUTER (pomo/rev/rand/class + bmexam_count + gpa)
# ------------------------------------------------------------

async def handle_pending_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    from menu_module import MENU_ADD_PENDING, MENU_COUNT_PENDING, MENU_EDIT_PENDING, MENU_NAV_STATE, handle_menu_pending, handle_menu_reply_keyboard
    if user_id in MENU_ADD_PENDING or user_id in MENU_COUNT_PENDING or user_id in MENU_EDIT_PENDING:
        consumed = await handle_menu_pending(update, context)
        if consumed:
            return
    consumed = await handle_menu_reply_keyboard(update, context)
    if consumed:
        return
    state = _pending_input.get(user_id)
    if not state:
        return
    text = (update.message.text or '').strip()
    stype = state['type']
    # gpa_ssc keeps state alive for a second question, so don't pop prematurely there
    if stype != 'gpa_ssc':
        _pending_input.pop(user_id, None)
    try:
        if stype == 'pomo_custom':
            try:
                minutes = max(1, min(10000, int(re.sub(r'[^0-9]', '', text) or '0')))
            except Exception:
                minutes = 0
            if minutes <= 0:
                await update.message.reply_text("❌ সঠিক সংখ্যা লিখুন (যেমন: 30)। আবার /timer দিন।")
            else:
                await start_pomodoro(update.effective_chat.id, update.effective_user.first_name or "User", minutes)
        elif stype == 'rev_count':
            await _start_practice_set(update.message, update.effective_user, state['mode'], text)
        elif stype == 'rand_count':
            await _start_practice_set(update.message, update.effective_user, 'random', text)
        elif stype == 'bmexam_count':
            await _start_practice_set(update.message, update.effective_user, 'bookmark', text)
        elif stype == 'gpa_ssc':
            # validate SSC GPA then ask HSC
            try:
                ssc = float(re.sub(r'[^0-9.]', '', text) or '0')
            except Exception:
                ssc = 0
            if ssc <= 0 or ssc > 5:
                _pending_input.pop(user_id, None)
                await update.message.reply_text("❌ সঠিক SSC GPA লিখুন (0.00 - 5.00)। আবার /gpa দিন।")
            else:
                _pending_input[user_id] = {'type': 'gpa_hsc', 'ssc': ssc}
                await update.message.reply_text("২) আপনার HSC GPA কত? (যেমন: 5.00)")
        elif stype == 'gpa_hsc':
            try:
                hsc = float(re.sub(r'[^0-9.]', '', text) or '0')
            except Exception:
                hsc = 0
            ssc = state.get('ssc', 0)
            if hsc <= 0 or hsc > 5:
                await update.message.reply_text("❌ সঠিক HSC GPA লিখুন (0.00 - 5.00)। আবার /gpa দিন।")
            else:
                # MBBS admission: SSC GPA×8 + HSC GPA×12 = /100
                ssc_part = ssc * 8
                hsc_part = hsc * 12
                score = ssc_part + hsc_part
                kata = 100 - score
                await update.message.reply_text(
                    f"🎯 **MBBS GPA Score Result**\n━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"📘 SSC GPA: {ssc:.2f} × 8 = **{ssc_part:.2f}**\n"
                    f"📗 HSC GPA: {hsc:.2f} × 12 = **{hsc_part:.2f}**\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🚀 **MBBS ভর্তি পরীক্ষায় আপনার GPA Score: ({score:.2f}/100)**\n"
                    f"✅ **কাটা যাবে: ({kata:.2f})**\n\n"
                    f"💪 বাকি {kata:.0f} নম্বরের জন্য MCQ practice চালিয়ে যান!",
                    parse_mode=ParseMode.MARKDOWN
                )
        elif stype == 'class_add':
            parts = [p.strip() for p in text.split('|')]
            if len(parts) < 3 or not parts[2].startswith('http'):
                await update.message.reply_text("❌ Format ভুল। আবার `/class add` দিন।\nFormat: `Subject | Chapter | YouTube Link`", parse_mode=ParseMode.MARKDOWN)
            else:
                client = get_supabase()
                row = {'subject': parts[0], 'chapter': parts[1], 'link': parts[2], 'created_at': datetime.now(BD_TZ).isoformat()}
                client.table('classes').insert(row).execute()
                mirror_insert('classes', row)
                await update.message.reply_text(f"✅ Class added!\n📘 {parts[0]} → {parts[1]}\n🔗 {parts[2]}")
                log(f"🎓 Class added: {parts[0]} / {parts[1]}")
    except Exception as e:
        log_error(f"Pending input error ({stype}): {e}")
        await safe_user_reply(update.message)
    raise ApplicationHandlerStop

# ============================================================
# SECTION 21C: v4.0 BACKGROUND TASKS (check-in + keep-alive)
# ============================================================

async def _scheduled_restart_task() -> None:
    """Disabled 2026-12-20: the 12h self-exit showed up as unexplained
    downtime (HTTP 520 while Render restarted) even with no load. Memory
    cleanup + RAM guard below handle real pressure; no clock restart."""
    log("Scheduled restart disabled: bot stays up, RAM guard only")
    while True:
        await asyncio.sleep(86400)
    await asyncio.sleep(12 * 3600)
    # Never restart mid-request: defer while student queue is non-empty
    # (2026-12-19 16:43 Render "exited early" mail — self-exit looked like
    # a crash; queue was empty then, but guard so it can never eat a request).
    while True:
        try:
            pending = queue_state.pending_count()
        except Exception:
            pending = 0
        if pending <= 0:
            break
        log(f"🔄 Scheduled restart deferred: {pending} pending request(s)")
        await asyncio.sleep(600)
    log("🔄 Scheduled restart: exiting cleanly for fresh RAM (Render will auto-restart)")
    os._exit(0)


async def _memory_cleanup_task() -> None:
    """v-RAM-fix: periodic hard trim + gc every 30 min, so caches/leaks never
    accumulate over days/weeks/months even if a cap is missed somewhere."""
    import gc
    await asyncio.sleep(300)
    while True:
        try:
            try:
                from exam_server import exam_store, _EXAM_STORE_MAX
                if len(exam_store) > _EXAM_STORE_MAX:
                    excess = len(exam_store) - _EXAM_STORE_MAX
                    for _ in range(excess):
                        exam_store.pop(next(iter(exam_store)), None)
                exam_count = len(exam_store)
            except Exception:
                exam_count = -1
            if len(_image_cache) > _IMAGE_CACHE_MAX:
                excess = len(_image_cache) - _IMAGE_CACHE_MAX
                for _ in range(excess):
                    _image_cache.pop(next(iter(_image_cache)), None)
            gc.collect()
            log(f"🧹 Memory cleanup: exam_store={exam_count}, image_cache={len(_image_cache)}")
        except Exception as e:
            log_error(f"[MemCleanup] {e}")
        await asyncio.sleep(1800)





async def _ram_guard_task() -> None:
    """Proactive RSS watchdog: self-restarts cleanly at 85% RAM (~435MB)
    before Render hard-kills the process at 512MB limit."""
    try:
        import psutil
    except ImportError:
        log("⚠️ [RAMGuard] psutil not installed -> proactive RAM guard disabled")
        return
    proc = psutil.Process(os.getpid())
    limit_mb = 512
    threshold_mb = int(limit_mb * 0.92)
    await asyncio.sleep(60)
    while True:
        try:
            rss_mb = proc.memory_info().rss / (1024 * 1024)
            if rss_mb >= threshold_mb:
                # Try to recover without downtime first; restart only if
                # still high after gc and no student queue is pending.
                import gc
                gc.collect()
                await asyncio.sleep(5)
                rss_mb = proc.memory_info().rss / (1024 * 1024)
                try:
                    pending = queue_state.pending_count()
                except Exception:
                    pending = 0
                if rss_mb >= threshold_mb and pending <= 0:
                    log(f"⚠️ [RAMGuard] RSS {rss_mb:.0f}MB >= {threshold_mb}MB after gc -> self-restart")
                    await asyncio.sleep(1)
                    os._exit(0)
                log(f"[RAMGuard] RSS {rss_mb:.0f}MB high but recovered/pending={pending}, staying up")
        except Exception as e:
            log_error(f"[RAMGuard] check failed: {e}")
        await asyncio.sleep(60)


async def _local_health_ok() -> bool:
    """Checks the app's OWN /health via localhost (127.0.0.1:7860) instead of
    the public Render URL. If this succeeds, the FastAPI server itself is
    definitely alive and the process isn't hung — any failure on the PUBLIC
    URL in that case is a network/DNS/Render-proxy issue, not a real outage,
    and should not spam the owner with false 'service down' alerts."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(f"http://127.0.0.1:{int(os.getenv('PORT', '7860'))}/health")
            return r.status_code == 200
    except Exception:
        return False


async def keepalive_task() -> None:
    """Self-ping own Render URL /health every 5 min for 24/7 uptime
    (prevents Render free-tier sleep). Alerts owner ONCE when a real outage
    starts (confirmed via localhost cross-check, not just the public URL
    failing) and ONCE when it recovers -- never repeats the same alert."""
    await asyncio.sleep(60)
    log("💓 Keep-alive task started")
    fails = 0
    was_down = False
    while True:
        if RENDER_URL:
            try:
                async with httpx.AsyncClient(timeout=20) as client:
                    r = await client.get(f"{RENDER_URL}/health")
                    fails = 0 if r.status_code == 200 else fails + 1
            except Exception:
                fails += 1
            if fails >= 3:
                if not await _local_health_ok():
                    if not was_down:
                        await notify_owner(f"🚨 AtlasBot keep-alive: {fails} consecutive /health failures — bot may be down.")
                        was_down = True
                else:
                    fails = 0  # localhost confirms app is fine -- was a network blip, not a real outage
            elif fails == 0 and was_down:
                await notify_owner("✅ AtlasBot keep-alive: service reachable again.")
                was_down = False
        await asyncio.sleep(300)


async def watchdog_task() -> None:
    """Independent watchdog — offset-timed second ping loop that detects
    downtime even if keepalive_task itself crashes, and attempts a self-wake.
    Alerts owner ONCE per outage (confirmed via localhost), not repeatedly."""
    await asyncio.sleep(150)
    log("🐕 Watchdog task started")
    fails = 0
    was_down = False
    while True:
        healthy = False
        if RENDER_URL:
            try:
                async with httpx.AsyncClient(timeout=20) as client:
                    r = await client.get(f"{RENDER_URL}/health")
                    healthy = r.status_code == 200
            except Exception:
                healthy = False
        if healthy:
            fails = 0
            if was_down:
                await notify_owner("✅ AtlasBot WATCHDOG: service reachable again.")
                was_down = False
        else:
            fails += 1
            log(f"⚠️ [Watchdog] health check failed ({fails} in a row)")
            if fails >= 2:
                if await _local_health_ok():
                    # App itself is fine -- public URL blip, not a real outage. Don't alert.
                    fails = 0
                    await asyncio.sleep(300)
                    continue
                if not was_down:
                    await notify_owner(f"🚨 AtlasBot WATCHDOG: service unreachable ({fails}x) — attempting self-wake.")
                    was_down = True
                if RENDER_URL:
                    try:
                        async with httpx.AsyncClient(timeout=30) as client:
                            await client.get(f"{RENDER_URL}/health")
                    except Exception:
                        pass
        await asyncio.sleep(300)


async def watchdog2_task() -> None:
    """3rd independent ping layer — different offset/interval than keepalive_task
    and watchdog_task so all three never crash/miss at the same moment.
    Alerts owner ONCE per outage (confirmed via localhost), not repeatedly."""
    await asyncio.sleep(240)
    log("🐕‍🦺 Watchdog-2 task started")
    fails = 0
    was_down = False
    while True:
        healthy = False
        if RENDER_URL:
            try:
                async with httpx.AsyncClient(timeout=25) as client:
                    r = await client.get(f"{RENDER_URL}/health")
                    healthy = r.status_code == 200
            except Exception:
                healthy = False
        if healthy:
            fails = 0
            if was_down:
                await notify_owner("✅ AtlasBot WATCHDOG-2: service reachable again.")
                was_down = False
        else:
            fails += 1
            if fails >= 2:
                if await _local_health_ok():
                    fails = 0
                    await asyncio.sleep(420)
                    continue
                if not was_down:
                    await notify_owner(f"🚨 AtlasBot WATCHDOG-2: unreachable ({fails}x) — self-wake attempt.")
                    was_down = True
                if RENDER_URL:
                    for _ in range(2):
                        try:
                            async with httpx.AsyncClient(timeout=30) as client:
                                await client.get(f"{RENDER_URL}/health")
                            break
                        except Exception:
                            await asyncio.sleep(5)
        await asyncio.sleep(420)


async def cross_bot_watchdog_task() -> None:
    """Mutual watchdog: also pings QuizBot's health endpoint (set via
    QUIZBOT_URL env). If QuizBot looks down, alerts owner ONCE per outage —
    and vice versa QuizBot pings this bot. Two separate services checking
    each other means a single service's total crash still gets detected."""
    quizbot_url = os.getenv("QUIZBOT_URL", "").rstrip("/")
    sca_url = os.getenv("SAVECONTENTATLAS_URL", "https://savecontentatlas.onrender.com").rstrip("/")
    if not quizbot_url and not sca_url:
        return
    await asyncio.sleep(200)
    log("🔗 Cross-bot watchdog (-> QuizBot, SaveContentAtlas) started")
    fails = 0
    was_down = False
    sca_fails = 0
    sca_was_down = False
    while True:
        if quizbot_url:
            healthy = False
            try:
                async with httpx.AsyncClient(timeout=45) as client:
                    r = await client.get(f"{quizbot_url}/health")
                    healthy = r.status_code == 200
                    if not healthy and r.status_code == 404:
                        r2 = await client.get(quizbot_url)
                        healthy = r2.status_code == 200
            except Exception:
                healthy = False
            if healthy:
                fails = 0
                if was_down:
                    await notify_owner("✅ QuizBot reachable again (cross-bot check).")
                    was_down = False
            else:
                fails += 1
                if fails >= 3 and not was_down:
                    await notify_owner(f"🚨 QuizBot unreachable via cross-bot check ({fails}x) — checked from AtlasBot.")
                    was_down = True
                if fails >= 3:
                    try:
                        async with httpx.AsyncClient(timeout=30) as client:
                            await client.get(quizbot_url)
                    except Exception:
                        pass
        if sca_url:
            sca_healthy = False
            try:
                async with httpx.AsyncClient(timeout=45) as client:
                    r2 = await client.get(sca_url)
                    sca_healthy = r2.status_code == 200
            except Exception:
                sca_healthy = False
            if sca_healthy:
                sca_fails = 0
                if sca_was_down:
                    await notify_owner("✅ SaveContentAtlas reachable again (cross-bot check).")
                    sca_was_down = False
            else:
                sca_fails += 1
                if sca_fails >= 3 and not sca_was_down:
                    await notify_owner(f"🚨 SaveContentAtlas unreachable via cross-bot check ({sca_fails}x) — checked from AtlasBot.")
                    sca_was_down = True
                if sca_fails >= 3:
                    try:
                        async with httpx.AsyncClient(timeout=30) as client:
                            await client.get(sca_url)
                    except Exception:
                        pass
        await asyncio.sleep(300)

def _get_active_checkin_users() -> List[int]:
    """Active = used bot on >=2 distinct days within last 3 days (via results table)."""
    try:
        client = get_supabase()
        cutoff = (datetime.now(BD_TZ) - timedelta(days=3)).isoformat()
        rows = client.table('results').select('user_id,created_at').gte('created_at', cutoff).limit(5000).execute().data or []
        daymap: Dict[int, set] = {}
        for r in rows:
            uid = r.get('user_id')
            day = str(r.get('created_at', ''))[:10]
            if uid and day:
                daymap.setdefault(uid, set()).add(day)
        return [uid for uid, days in daymap.items() if len(days) >= 2]
    except Exception as e:
        log_error(f"_get_active_checkin_users error: {e}")
        return []

async def checkin_scheduler() -> None:
    """Every 6h send a check-in poll to active users. OFF 12am-7am BD.
    v4.1: last-sent time persisted in `settings` so a process restart
    (e.g. Render free-tier sleep/wake) doesn't immediately re-fire it."""
    await asyncio.sleep(120)
    log("🔔 Check-in scheduler started")
    while True:
        try:
            now = datetime.now(BD_TZ)
            if 0 <= now.hour < 7:
                # sleep until 7am BD
                nxt = now.replace(hour=7, minute=0, second=0, microsecond=0)
                await asyncio.sleep(max(60, (nxt - now).total_seconds()))
                continue

            last_str = (await _db(get_setting, 'checkin_last_sent_at', ''))
            if last_str:
                try:
                    last_dt = datetime.fromisoformat(last_str)
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=BD_TZ)
                    elapsed = (now - last_dt).total_seconds()
                    if elapsed < 6 * 3600:
                        await asyncio.sleep(max(60, 6 * 3600 - elapsed))
                        continue
                except Exception:
                    pass

            users = (await _db(_get_active_checkin_users))
            log(f"🔔 Check-in: {len(users)} active users")
            for uid in users:
                try:
                    msg = await application.bot.send_poll(
                        chat_id=uid,
                        question="📚 আজকে পড়াশোনা কেমন চলছে?",
                        options=["🔥 পুরোদমে চলছে", "🙂 মোটামুটি", "😅 এখনো শুরু করিনি", "💪 মোটিভেশন দরকার"],
                        is_anonymous=False,
                    )
                    _checkin_polls[msg.poll.id] = uid
                    await asyncio.sleep(0.1)
                except Forbidden:
                    continue
                except Exception:
                    continue
            (await _db(set_setting, 'checkin_last_sent_at', now.isoformat()))
        except Exception as e:
            log_error(f"checkin_scheduler error: {e}")
        await asyncio.sleep(6 * 3600)  # every 6 hours

# ============================================================
# SECTION 22: SYSTEM & SETUP
# ============================================================

async def daily_reset_scheduler() -> None:
    log("⏰ Daily reset scheduler started")
    while True:
        try:
            now = datetime.now(BD_TZ)
            midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            wait_seconds = (midnight - now).total_seconds()
            log(f"⏰ Next daily reset in {wait_seconds/3600:.1f} hours")
            await asyncio.sleep(wait_seconds)
            log("🔄 Running daily reset...")
            (await _db(reset_daily_usage))
            try:
                await enforce_quotas()
                log("✅ Storage quota enforcement complete")
            except Exception as qe:
                log_error(f"enforce_quotas error: {qe}")
            log("✅ Daily reset complete!")
        except Exception as e:
            log_error(f"Daily reset scheduler error: {e}")
            await asyncio.sleep(60)

# ============================================================
# SECTION: /ping — Owner Bot Status Dashboard
# ============================================================

async def cmd_whcheck(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: Telegram-কে সরাসরি জিজ্ঞেস করে বর্তমানে কোন URL-এ
    webhook active আছে — traffic ঠিক Render service-এ আসছে কিনা
    নিশ্চিত হওয়ার জন্য (guess না করে)।"""
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু Owner ব্যবহার করতে পারবেন।")
        return
    try:
        wh = await application.bot.get_webhook_info()
        await update.message.reply_text(
            f"🔗 Active Webhook URL:\n{wh.url or '(কোনোটাই সেট নেই)'}\n\n"
            f"📊 Pending updates: {wh.pending_update_count}\n"
            f"❌ Last error: {wh.last_error_message or 'নেই'}\n"
            f"🕐 Last error time: {wh.last_error_date or 'নেই'}\n"
            f"🔌 Max connections: {wh.max_connections}"
        )
    except Exception as e:
        await update.message.reply_text(f"⚠️ Error: {type(e).__name__}: {str(e)[:300]}")


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ping — QuizBot-style: instant, in-memory only (no DB / no user scan)."""
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু Owner ব্যবহার করতে পারবেন।")
        return
    try:
        _t0 = time.time()
        sent = await update.message.reply_text("🏓 Pong!")
        now = datetime.now(BD_TZ)
        if _bot_start_time:
            secs_total = int((now - _bot_start_time).total_seconds())
            d, rem = divmod(secs_total, 86400)
            h, rem = divmod(rem, 3600)
            m, _ = divmod(rem, 60)
            uptime_str = (f"{d}d " if d else "") + f"{h}h {m}m"
            start_str = _bot_start_time.strftime("%d-%b %I:%M %p")
        else:
            uptime_str, start_str = "অজানা", "অজানা"
        latency_ms = int((time.time() - _t0) * 1000)
        text = (
            "🏓 <b>Pong! ATLAS Bot Online</b>\n\n"
            f"⚡ <b>Latency:</b> {latency_ms}ms\n"
            f"🖥 <b>Running on:</b> Render\n"
            f"🕐 চালু হয়েছে: {start_str}\n"
            f"⏱ Active আছে: {uptime_str}\n"
            f"⏸ MCQ generation: বন্ধ"
        )
        try:
            await sent.edit_text(text, parse_mode=ParseMode.HTML)
        except Exception:
            await update.message.reply_text(text, parse_mode=ParseMode.HTML)
    except Exception as e:
        log_error(f"cmd_ping error: {e}")
        await update.message.reply_text("🏓 Pong! (stats error)")

# ============================================================
# SECTION: LIVE QUIZ (CSV-based, auto-pin pre-message)
# ============================================================

_live_quiz_sessions: Dict[int, Dict] = {}

async def cmd_live(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = get_user_info(update)
    if not is_admin(user['user_id']):
        await update.message.reply_text("❌ এই কমান্ড শুধু এডমিন ব্যবহার করতে পারবেন।")
        return
    reply = update.message.reply_to_message
    if not reply or not reply.document:
        await update.message.reply_text(
            "📋 <b>Live Quiz - ব্যবহার:</b>\n\n"
            "1. একটি CSV ফাইল আপলোড করুন\n"
            "2. সেই ফাইলে reply দিয়ে /live লিখুন\n\n"
            "<b>CSV Format:</b>\n"
            "<code>question,option_a,option_b,option_c,option_d,answer,explanation</code>\n\n"
            "answer = 0(A), 1(B), 2(C), 3(D)\n"
            "explanation ঐচ্ছিক",
            parse_mode=ParseMode.HTML
        )
        return
    file_name = reply.document.file_name or ""
    if not file_name.lower().endswith('.csv'):
        await update.message.reply_text("❌ শুধু CSV ফাইল সাপোর্টেড। .csv এক্সটেনশনের ফাইল দিন।")
        return
    try:
        wait_msg = await update.message.reply_text("⏳ CSV ফাইল পড়া হচ্ছে...")
        file = await reply.document.get_file()
        file_bytes = bytes(await file.download_as_bytearray())
        csv_text = file_bytes.decode('utf-8-sig')
        reader = csv.reader(StringIO(csv_text))
        rows = list(reader)
        if len(rows) < 2:
            await wait_msg.edit_text("❌ CSV ফাইলে কোনো প্রশ্ন পাওয়া যায়নি। Header + data rows থাকতে হবে।")
            return
        header = [h.strip().lower() for h in rows[0]]
        mcqs = []
        for row_num, row in enumerate(rows[1:], 2):
            if len(row) < 5:
                continue
            try:
                q = row[0].strip()
                opts = [row[1].strip(), row[2].strip(), row[3].strip(), row[4].strip()]
                ans = int(row[5].strip()) if len(row) > 5 and row[5].strip().isdigit() else 0
                exp = row[6].strip() if len(row) > 6 else ""
                if not q or not all(opts):
                    continue
                mcqs.append({
                    'question': q,
                    'options': opts,
                    'answer': min(ans, 3),
                    'explanation': exp,
                })
            except Exception:
                continue
        if not mcqs:
            await wait_msg.edit_text("❌ CSV থেকে কোনো valid MCQ parse করা যায়নি। Format চেক করুন।")
            return
        chat_id = update.effective_chat.id
        settings = (await _db(get_all_settings))
        timer = int(settings.get('timer_seconds', DEFAULT_TIMER))
        pre_text = (
            f"🔴 <b>LIVE QUIZ শুরু হচ্ছে!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n\n"
            f"📝 মোট প্রশ্ন: <b>{len(mcqs)}</b>\n"
            f"⏱️ প্রতি প্রশ্নে: <b>{timer}</b> সেকেন্ড\n"
            f"📄 Source: <b>{file_name}</b>\n\n"
            f"⚡ প্রস্তুত হও! কিছুক্ষণের মধ্যেই প্রশ্ন আসবে!\n"
            f"━━━━━━━━━━━━━━━━━━━━━━"
        )
        pre_msg = await application.bot.send_message(
            chat_id=chat_id, text=pre_text, parse_mode=ParseMode.HTML
        )
        try:
            await application.bot.pin_chat_message(
                chat_id=chat_id, message_id=pre_msg.message_id, disable_notification=False
            )
        except Exception as pin_err:
            log_error(f"Live quiz pin error: {pin_err}")
        await wait_msg.edit_text(f"✅ {len(mcqs)} টি প্রশ্ন পাওয়া গেছে! Live Quiz শুরু হচ্ছে...")
        await send_countdown(chat_id)
        for i, mcq in enumerate(mcqs):
            try:
                q_text = f"প্রশ্ন {i+1}/{len(mcqs)}\n\n{_strip_html_text(mcq['question'])}"
                if len(q_text) > 300:
                    q_text = q_text[:297] + "..."
                exp_text = _strip_html_text(mcq.get('explanation', ''))
                if len(exp_text) > 200:
                    exp_text = exp_text[:197] + "..."
                options = [_strip_html_text(o)[:100] for o in mcq['options'][:4]]
                correct_id = mcq.get('answer', 0)
                try:
                    correct_id = int(correct_id)
                except (TypeError, ValueError):
                    correct_id = 0
                if correct_id >= len(options) or correct_id < 0:
                    correct_id = 0
                await application.bot.send_poll(
                    chat_id=chat_id, question=q_text, options=options,
                    type=Poll.QUIZ, correct_option_id=correct_id,
                    explanation=exp_text or None, is_anonymous=True,
                    open_period=timer,
                )
                if i < len(mcqs) - 1:
                    await asyncio.sleep(timer + 1)
            except Exception as e:
                log_error(f"Live quiz Q{i+1} error: {e}")
                continue
        done_text = (
            f"✅ <b>LIVE QUIZ শেষ!</b>\n\n"
            f"📝 মোট {len(mcqs)} টি প্রশ্ন পাঠানো হয়েছে।\n"
            f"📊 উপরে scroll করে সব answer দেখুন!"
        )
        await application.bot.send_message(chat_id=chat_id, text=done_text, parse_mode=ParseMode.HTML)
        log(f"🔴 Live Quiz completed: {len(mcqs)} questions, chat={chat_id}")
    except Exception as e:
        log_error(f"cmd_live error: {e}")
        await update.message.reply_text("⏳ কিছু একটা সমস্যা হয়েছে। অনুগ্রহ করে আবার চেষ্টা করুন। 🙏")

async def global_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    tb = "".join(traceback.format_exception(type(err), err, err.__traceback__))[:1500] if err else str(context.error)
    log_error(f"Uncaught handler error: {err}\n{tb}")
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                "⏳ কিছু একটা সমস্যা হয়েছে। অনুগ্রহ করে আবার চেষ্টা করুন। 🙏"
            )
    except Exception:
        pass

async def register_handlers() -> None:
    application.add_error_handler(global_error_handler)
    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("mcq", cmd_mcq))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("all", cmd_all))
    application.add_handler(CommandHandler("bm", cmd_bm))
    application.add_handler(CommandHandler("bmexam", cmd_bmexam))
    application.add_handler(CommandHandler("gpa", cmd_gpa))
    application.add_handler(CommandHandler("info", cmd_info))
    application.add_handler(CommandHandler("permit", cmd_permit))
    application.add_handler(CommandHandler("limit", cmd_limit))
    application.add_handler(CommandHandler("free", cmd_free))
    application.add_handler(CommandHandler("daily", cmd_daily))
    application.add_handler(CommandHandler("setneg", cmd_setneg))
    application.add_handler(CommandHandler("settimer", cmd_settimer))
    application.add_handler(CommandHandler("tag", cmd_tag))
    application.add_handler(CommandHandler("exp", cmd_exp))
    application.add_handler(CommandHandler("log", cmd_log))
    application.add_handler(CommandHandler("error", cmd_error))
    application.add_handler(CommandHandler("speed", cmd_speed))
    application.add_handler(CommandHandler("prompt", cmd_prompt))
    application.add_handler(CommandHandler("send", cmd_send))
    application.add_handler(CommandHandler("timer", cmd_timer))
    application.add_handler(CommandHandler("live", cmd_live))
    application.add_handler(CommandHandler("ping", cmd_ping))
    application.add_handler(CommandHandler("whcheck", cmd_whcheck))
    application.add_handler(CommandHandler("progress", cmd_progress))
    application.add_handler(CommandHandler("revision", cmd_revision))
    application.add_handler(CommandHandler("report", cmd_report))
    application.add_handler(CommandHandler("random", cmd_random))
    application.add_handler(CommandHandler("class", cmd_class))
    application.add_handler(CommandHandler("pdfc", cmd_pdfc))
    application.add_handler(CommandHandler("tf", cmd_tf))
    application.add_handler(CommandHandler("done", cmd_pdfc_done))
    application.add_handler(CommandHandler("cancel", cmd_pdfc_cancel))
    from auto_module import cmd_auto, cmd_chorchatoken
    application.add_handler(CommandHandler("auto", cmd_auto))
    application.add_handler(CommandHandler("chorchatoken", cmd_chorchatoken))
    application.add_handler(CommandHandler("atlas", cmd_atlas))
    application.add_handler(CommandHandler("txt", cmd_txt))
    from menu_module import cmd_menu
    application.add_handler(CommandHandler("menu", cmd_menu))
    application.add_handler(PollAnswerHandler(handle_poll_answer))
    application.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_image))

    async def _menu_csv_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        from menu_module import MENU_ADD_PENDING, handle_menu_pending
        if update.effective_user.id in MENU_ADD_PENDING:
            await handle_menu_pending(update, context)

    application.add_handler(MessageHandler(filters.Document.FileExtension("csv"), _menu_csv_router))
    async def _dm_poll_links_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        from poll_copy import handle_dm_poll_links
        try:
            handled = await handle_dm_poll_links(update, context)
        except ApplicationHandlerStop:
            raise
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            log_error(f"[pollcopy] router crashed: {e}\n{tb}")
            try:
                await update.message.reply_text(
                    f"⚠️ Router error: {type(e).__name__}\n📝 {str(e)[:400]}"
                )
            except Exception:
                pass
            handled = False
        if handled:
            raise ApplicationHandlerStop
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _dm_poll_links_router), group=-1)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_pending_input), group=0)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_prompt_edit_text), group=1)
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text), group=2)
    application.add_handler(CallbackQueryHandler(handle_callback))
    log("✅ All handlers registered")

async def set_bot_commands() -> None:
    """User menu = user commands only. Owner gets full set via owner-scope.
    v5.27: added retry — a transient failure here previously left the "/"
    menu empty/stale for the rest of the process lifetime since this only
    ever ran once at startup with no retry on failure."""
    user_commands = [
        BotCommand("menu", "📋 Main Menu"),
        BotCommand("start", "🤖 বট শুরু / স্বাগতম"),
        BotCommand("all", "📚 আমার সব MCQ সেট দেখুন"),
        BotCommand("bmexam", "🔖 Bookmark MCQ দিয়ে Exam"),
        BotCommand("gpa", "🎯 MBBS GPA Score হিসাব"),
        BotCommand("timer", "🍅 Pomodoro Study Timer"),
        BotCommand("revision", "🔁 আগের MCQ ঝালাই"),
        BotCommand("random", "🎲 Random MCQ Practice"),
        BotCommand("atlas", "📊 Poll-এ reply করে অপশন ব্যাখ্যা"),
        BotCommand("progress", "📊 নিজের অগ্রগতি দেখুন"),
        BotCommand("report", "📈 বিগত দিনের Report"),
        BotCommand("class", "🎓 এটলাসের ফ্রী ক্লাস"),
        BotCommand("bm", "🔖 Bookmark PDF ডাউনলোড"),
        BotCommand("pdfc", "📸 একাধিক Image → PDF"),
        BotCommand("help", "❓ সাহায্য"),
    ]
    for attempt in range(3):
        try:
            await application.bot.set_my_commands(user_commands, scope=BotCommandScopeDefault())
            break
        except Exception as e:
            log_error(f"set_my_commands (default scope) attempt {attempt+1}/3 failed: {e}")
            if attempt < 2:
                await asyncio.sleep(2)
    # Owner gets everything (user + admin)
    if OWNER_ID:
        from telegram import BotCommandScopeChat
        owner_commands = user_commands + [
            BotCommand("info", "👥 ইউজার রিপোর্ট"),
            BotCommand("speed", "⚡ MCQ speed report"),
            BotCommand("permit", "✅ ইউজার পারমিট"),
            BotCommand("limit", "⚙️ লিমিট সেট"),
            BotCommand("free", "🔢 ফ্রি লিমিট"),
            BotCommand("daily", "🔢 পারমিটেড লিমিট"),
            BotCommand("setneg", "➖ নেগেটিভ মার্ক"),
            BotCommand("settimer", "⏱️ কুইজ টাইমার"),
            BotCommand("tag", "🏷️ কুইজ ট্যাগ"),
            BotCommand("exp", "📝 Exp suffix"),
            BotCommand("prompt", "📋 প্রম্পট ম্যানেজ"),
            BotCommand("send", "📨 ব্রডকাস্ট"),
            BotCommand("log", "📋 এরর লগ"),
            BotCommand("error", "🚨 Latest error"),
            BotCommand("auto", "🌐 Chorcha /auto scraping"),
            BotCommand("chorchatoken", "🔑 Chorcha token save"),
        ]
        for attempt in range(3):
            try:
                await application.bot.set_my_commands(owner_commands, scope=BotCommandScopeChat(chat_id=OWNER_ID))
                break
            except Exception as e:
                log_error(f"set_my_commands (owner scope) attempt {attempt+1}/3 failed: {e}")
                if attempt < 2:
                    await asyncio.sleep(2)
    log("✅ Bot commands set (user menu + owner full)")

async def setup_bot() -> None:
    global application, BOT_USERNAME
    log("🚀 Setting up bot application...")
    # Custom HTTPXRequest: HTTP/1.1 + no keepalive avoids TLS handshake
    # failures seen with the default transport.
    request_kwargs = dict(
        connection_pool_size=16,
        connect_timeout=30,
        read_timeout=60,
        write_timeout=60,
        pool_timeout=30,
        http_version="1.1",
    )
    bot_request = HTTPXRequest(**request_kwargs)
    get_updates_request = HTTPXRequest(**request_kwargs)
    builder = ApplicationBuilder().token(BOT_TOKEN)
    # Render reaches api.telegram.org directly — no proxy base_url.
    application = (
        builder
        .request(bot_request)
        .get_updates_request(get_updates_request)
        .concurrent_updates(int(os.getenv("CONCURRENT_UPDATES", "16")))
        .build()
    )
    await register_handlers()
    await set_bot_commands()
    # fetch bot username for deep links (Share & Challenge)
    try:
        me = await application.bot.get_me()
        BOT_USERNAME = me.username or ""
        log(f"🤖 Bot username: @{BOT_USERNAME}")
    except Exception as e:
        log_error(f"get_me failed: {e}")
    async def _supervised(coro_fn, name):
        """Core background task crash korle silently die na kore auto-restart hobe.
        Exponential backoff + alert-spam prevent (repeated crash e max 3 alert)."""
        fail_count = 0
        while True:
            try:
                await coro_fn()
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                fail_count += 1
                wait = min(10 * (2 ** min(fail_count - 1, 5)), 300)  # 10s -> 300s cap
                log_error(f"⚠️ [Supervisor] {name} crashed ({fail_count}x): {e} — restarting in {wait}s")
                if fail_count <= 3:
                    try:
                        await notify_owner(f"⚠️ Background task '{name}' crashed ({fail_count}x), auto-restarting: {e}")
                    except Exception:
                        pass
                await asyncio.sleep(wait)

    asyncio.create_task(_supervised(daily_reset_scheduler, "daily_reset_scheduler"))
    asyncio.create_task(_supervised(keepalive_task, "keepalive_task"))
    asyncio.create_task(_supervised(_memory_cleanup_task, "_memory_cleanup_task"))

    asyncio.create_task(_supervised(watchdog_task, "watchdog_task"))
    asyncio.create_task(_supervised(watchdog2_task, "watchdog2_task"))
    # cross_bot_watchdog_task disabled — cross-bot alerts not needed
    # asyncio.create_task(_supervised(cross_bot_watchdog_task, "cross_bot_watchdog_task"))
    asyncio.create_task(_supervised(checkin_scheduler, "checkin_scheduler"))
    asyncio.create_task(_tg_reset_wake())  # one startup drain, then event-driven wakes only
    log("✅ Bot setup complete!")

# ============================================================
# SECTION 23: WEBHOOK SETUP
# ============================================================

_bot_loop = None

def setup_webhook_route(fastapi_app):
    from fastapi import Request
    from fastapi.responses import PlainTextResponse

    @fastapi_app.post('/webhook')
    async def webhook(request: Request):
        token = request.headers.get('X-Bot-Token', '')
        if token != BOT_TOKEN:
            return PlainTextResponse('Unauthorized', status_code=401)
        data = await request.json()
        if data and application and _bot_loop:
            update = Update.de_json(data, application.bot)
            asyncio.run_coroutine_threadsafe(application.process_update(update), _bot_loop)
        return PlainTextResponse('OK')

    @fastapi_app.post('/tg-reset-wake')
    async def tg_reset_wake(request: Request):
        # Edge calls this only when a reset OTP is queued. No code/chat
        # data in the request; bot fetches via bot-token-proven edge call.
        if _bot_loop and application:
            # Fire-and-forget: awaiting here queues wakes behind the lock
            # when edge retries. Status endpoint carries the last result.
            if not _tg_reset_wake_running:
                globals()["_tg_reset_wake_running"] = True
                async def _run():
                    try:
                        await _tg_reset_wake()
                    finally:
                        globals()["_tg_reset_wake_running"] = False
                asyncio.run_coroutine_threadsafe(_run(), _bot_loop)
            return PlainTextResponse('OK')
        # Not ready yet (cold start): tell edge to retry instead of a
        # fake OK that would strand the queued code.
        return PlainTextResponse('NOT_READY', status_code=503)

    @fastapi_app.get('/tg-reset-status')
    async def tg_reset_status():
        return PlainTextResponse(
            f"remaining={_tg_reset_last_remaining} running={_tg_reset_wake_running} "
            f"error={_tg_reset_last_error}")

    @fastapi_app.post('/webhook/{token}')
    async def webhook_direct(token: str, request: Request):
        # Telegram সরাসরি এই URL কল করে
        # (token path-এ থাকে, কোনো custom header না), তাই request body
        # পাওয়ার সাথে সাথেই token path-parameter দিয়ে যাচাই হয়।
        if token != BOT_TOKEN:
            return PlainTextResponse('Unauthorized', status_code=401)
        data = await request.json()
        if data and application and _bot_loop:
            update = Update.de_json(data, application.bot)
            asyncio.run_coroutine_threadsafe(application.process_update(update), _bot_loop)
        return PlainTextResponse('OK')


# ============================================================
# SECTION 24: MAIN ENTRY POINT
# ============================================================

async def main() -> None:
    global _bot_loop, _bot_start_time
    _bot_loop = asyncio.get_event_loop()
    _bot_start_time = datetime.now(BD_TZ)
    log("=" * 60)
    log("🚀 ATLAS MCQ BOT STARTING (WEBHOOK MODE) - v4.0")
    log("=" * 60)
    log("📦 Initializing database...")
    init_database()
    get_supabase_backup()
    bind_supabase(get_supabase)
    if d1_enabled():
        await bootstrap_d1_schema()
        log("✅ D1 dual storage enabled")
    else:
        log("ℹ️ D1 not configured — running Supabase-only")
    log("🤖 Setting up bot...")
    await setup_bot()
    await application.initialize()
    await application.start()
    # Webhook always points at this single Render service.
    webhook_url = f"{RENDER_URL}/webhook/{BOT_TOKEN}"
    try:
        current_wh = await application.bot.get_webhook_info()
        if current_wh.url == webhook_url:
            log(f"✅ Webhook already correctly set: {webhook_url} (skipping set_webhook call)")
        else:
            for attempt in range(4):
                try:
                    await application.bot.set_webhook(
                        max_connections=40, url=webhook_url,
                        allowed_updates=["message", "callback_query", "poll_answer", "poll"],
                        drop_pending_updates=True
                    )
                    log(f"✅ Webhook set: {webhook_url}")
                    break
                except Exception as e:
                    wait_s = getattr(e, "retry_after", None) or (2 ** attempt)
                    if attempt == 3:
                        raise
                    log_error(f"Webhook set attempt {attempt+1} failed ({e}), retrying in {wait_s}s...")
                    await asyncio.sleep(wait_s)
    except Exception as e:
        log_error(f"Webhook set failed (will retry on first update): {e}")
    from exam_server import app as fastapi_app
    setup_webhook_route(fastapi_app)
    _port = int(os.getenv("PORT", "7860"))
    log(f"🌐 Starting exam+webhook server on port {_port}...")
    import uvicorn
    config = uvicorn.Config(fastapi_app, host="0.0.0.0", port=_port, log_level="warning")
    server = uvicorn.Server(config)
    log("✅ Bot is running in webhook mode!")
    log("=" * 60)
    await server.serve()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("🛑 Bot stopped by user")
    except Exception as e:
        # No fallback server: exit nonzero so Render restarts the process.
        log_error(f"Fatal error: {e}")
        import traceback
        traceback.print_exc()
        raise SystemExit(1)
