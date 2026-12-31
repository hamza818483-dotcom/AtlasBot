"""
ATLAS MCQ BOT - Exam Server (generation service removed).
"""

# ============================================================
# SECTION 1: IMPORTS
# ============================================================
import os
import json
import uuid
import base64
import asyncio
import time
import random
import traceback
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, List, Any
from io import BytesIO

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from supabase import create_client, Client
import httpx
from PIL import Image

# ============================================================
# SECTION 2: CONFIGURATION
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
PUBLIC_BASE_URL = os.getenv("RENDER_URL", "https://atlasbot-q4f4.onrender.com").rstrip("/")
BASE_URL = PUBLIC_BASE_URL
AI_OFF_MSG = "⏸️ MCQ তৈরি এখন সাময়িকভাবে বন্ধ আছে। নতুন সিস্টেম চালু হলে আবার চেষ্টা করুন।"

SUPABASE_URL = "https://wbdyjpjbczfunyhhmtry.supabase.co"
SUPABASE_KEY = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6IndiZHlqcGpiY3pmdW55aGhtdHJ5Iiwicm9sZSI6ImFub24iLCJpYXQiOjE3ODA2OTI5ODAsImV4cCI6MjA5NjI2ODk4MH0.0WR1sgVsl_1XWZfSd0Pwoe6Uxp-2GMTksfseMn5aWjg"

# Backup Supabase (optional mirror — silently skipped if not set)
SUPABASE_BACKUP_URL = os.getenv("SUPABASE_BACKUP_URL", "").rstrip("/")
SUPABASE_BACKUP_KEY = os.getenv("SUPABASE_BACKUP_KEY", "")

SEC_PER_QUESTION = 30
NEGATIVE_MARK = 0.50
FREE_NEW_EXAM_LIMIT = 2
PERMITTED_NEW_EXAM_LIMIT = 20
NEW_PRACTICE_COUNT = 15
CHROMIUM_PATH = os.getenv("CHROMIUM_PATH", "/usr/bin/chromium")

PROMPT_DISPLAY_NAMES = {
    "prompt_1": "🩺 Medical Standard MCQ",
    "prompt_2": "✅ সত্য-মিথ্যার প্রশ্ন",
    "prompt_3": "🔥 কঠিন প্রশ্ন",
    "prompt_mixed": "🎲 Mixed",
    "preread": "📖 Page পড়া (Preread)",
    "qbm_extract": "📄 শুধুমাত্র পেইজের MCQ",
}

try:
    BD_TZ = timezone(timedelta(hours=6))
except:
    BD_TZ = datetime.now().astimezone().tzinfo

# ============================================================
# SECTION 3: SUPABASE CLIENT
# ============================================================
supabase: Client = None
supabase_backup: Client = None
exam_store: Dict[str, Dict] = {}
_EXAM_STORE_MAX = 100  # v-RAM-fix: each entry holds a full mcqs list (can be large) — cap hard

def get_supabase() -> Client:
    global supabase
    if supabase is None:
        try:
            supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
            print("✅ Supabase client initialized (Exam Server)")
        except Exception as e:
            print(f"❌ Supabase init failed: {e}")
            raise
    return supabase

def get_supabase_backup() -> Optional[Client]:
    global supabase_backup
    if not SUPABASE_BACKUP_URL or not SUPABASE_BACKUP_KEY:
        return None
    if supabase_backup is None:
        try:
            supabase_backup = create_client(SUPABASE_BACKUP_URL, SUPABASE_BACKUP_KEY)
            print("✅ Supabase BACKUP client initialized (Exam Server)")
        except Exception as e:
            print(f"⚠️ Supabase backup init failed: {e}")
            return None
    return supabase_backup

def _mirror_insert(table: str, row: Dict) -> None:
    """Best-effort mirror to backup DB. Never raises."""
    try:
        bk = get_supabase_backup()
        if bk:
            bk.table(table).insert(row).execute()
    except Exception as e:
        print(f"Backup mirror({table}) skipped: {e}")

def store_exam(quiz_id: str, mcqs: List[Dict], topic: str = "", page: int = 1,
               tag: str = "", image_file_id: str = "", is_new_gen: bool = False,
               src_cache_id: str = None, chat_id: int = None, message_id: int = None,
               prompt_type: str = "prompt_1") -> str:
    if len(exam_store) >= _EXAM_STORE_MAX:
        exam_store.pop(next(iter(exam_store)), None)  # evict oldest (dict insertion order)
    exam_store[quiz_id] = {
        "mcqs": mcqs, "topic": topic, "page": page, "tag": tag,
        "image_file_id": image_file_id, "is_new_gen": is_new_gen,
        "regen_count": 0, "src_cache_id": src_cache_id or quiz_id,
        "chat_id": chat_id, "message_id": message_id,
        "prompt_type": prompt_type,
        "created_at": datetime.now(BD_TZ).isoformat(),
    }
    print(f"📦 Exam stored: {quiz_id} ({len(mcqs)} questions)")
    return quiz_id

# Scale: run blocking Supabase/rehydrate work in a thread pool so slow DB
# calls never freeze the event loop for other users.
from concurrent.futures import ThreadPoolExecutor as _TPE
_DB_POOL = _TPE(max_workers=int(os.getenv("DB_THREADS", "12")), thread_name_prefix="examdb")


async def _db(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(_DB_POOL, fn, *args)


_EXAM_GEN_SEM = asyncio.Semaphore(int(os.getenv("EXAM_GEN_CONCURRENCY", "4")))  # RAM guard for website "new exam" generation


def _get_exam(cache_id: str) -> Optional[Dict]:
    if cache_id in exam_store:
        return exam_store[cache_id]
    try:
        client = get_supabase()
        result = client.table('mcqs').select('*').eq('quiz_id', cache_id).execute()
        if result.data and len(result.data) > 0:
            row = result.data[0]
            mcqs = json.loads(row['mcqs']) if isinstance(row['mcqs'], str) else row['mcqs']
            store_exam(
                quiz_id=cache_id, mcqs=mcqs,
                topic=PROMPT_DISPLAY_NAMES.get(row.get('prompt_type', 'prompt_1'), 'ATLAS Special MCQ'),
                page=1, tag="",
                image_file_id=row.get('image_file_id', ''),
                is_new_gen=False, src_cache_id=cache_id,
                chat_id=row.get('chat_id'),
                message_id=row.get('message_id'),
                prompt_type=row.get('prompt_type', 'prompt_1')
            )
            return exam_store[cache_id]
    except Exception as e:
        print(f"Exam rehydrate failed: {e}")
    return None

# ============================================================
# SECTION 6: DATABASE HELPERS
# ============================================================

def get_user_data(user_id: int) -> Optional[Dict]:
    try:
        client = get_supabase()
        result = client.table('users').select('*').eq('user_id', user_id).execute()
        if result.data:
            return result.data[0]
        return None
    except Exception as e:
        print(f"get_user_data error: {e}")
        return None

def check_new_exam_limit(user_id: int) -> tuple:
    if not user_id or user_id == 0:
        return True, 0, FREE_NEW_EXAM_LIMIT, False
    user = get_user_data(user_id)
    if not user:
        return True, 0, FREE_NEW_EXAM_LIMIT, False
    is_perm = user.get('is_permitted', False)
    used = user.get('new_exam_count', 0) or 0
    limit = PERMITTED_NEW_EXAM_LIMIT if is_perm else FREE_NEW_EXAM_LIMIT
    last_reset = user.get('last_new_exam_reset', '')
    today = datetime.now(BD_TZ).strftime('%Y-%m-%d')
    if last_reset != today:
        try:
            client = get_supabase()
            client.table('users').update({'new_exam_count': 0, 'last_new_exam_reset': today}).eq('user_id', user_id).execute()
            used = 0
        except:
            pass
    return used < limit, used, limit, is_perm

def increment_new_exam_count(user_id: int) -> int:
    if not user_id or user_id == 0:
        return 0
    try:
        user = get_user_data(user_id)
        if user:
            new_count = (user.get('new_exam_count', 0) or 0) + 1
            client = get_supabase()
            client.table('users').update({
                'new_exam_count': new_count,
                'last_new_exam_reset': datetime.now(BD_TZ).strftime('%Y-%m-%d')
            }).eq('user_id', user_id).execute()
            return new_count
        return 0
    except Exception as e:
        print(f"increment_new_exam_count error: {e}")
        return 0

def save_result_to_db(user_id: int, cache_id: str, user_name: str, topic: str,
                      page: int, total: int, correct: int, wrong: int,
                      skipped: int, time_taken: int) -> bool:
    try:
        neg = wrong * NEGATIVE_MARK
        final_score = correct - neg
        row = {
            'user_id': user_id, 'quiz_id': cache_id,
            'quiz_name': topic or f'Exam_{cache_id[:6]}',
            'total': total, 'correct': correct, 'wrong': wrong,
            'skipped': skipped, 'time_taken': time_taken,
            'mark': final_score, 'negative_mark': neg,
            'created_at': datetime.now(BD_TZ).isoformat()
        }
        client = get_supabase()
        client.table('results').insert(row).execute()
        _mirror_insert('results', row)
        return True
    except Exception as e:
        print(f"save_result error: {e}")
        return False

def save_bookmark_to_db(user_id: int, cache_id: str, question_index: int,
                        question_data: Dict, topic: str = '', page: int = 0) -> tuple:
    try:
        now = datetime.now(BD_TZ)
        row = {
            'user_id': user_id, 'cache_id': cache_id,
            'question_index': question_index,
            'question_data': json.dumps(question_data, ensure_ascii=False),
            'topic': topic, 'page': page,
            'created_at': int(now.timestamp())
        }
        client = get_supabase()
        try:
            client.table('bookmarks').insert(row).execute()
        except Exception as e1:
            if "22P02" in str(e1) or "invalid input syntax" in str(e1):
                row['created_at'] = now.isoformat()
                client.table('bookmarks').insert(row).execute()
            else:
                raise e1
        _mirror_insert('bookmarks', row)
        return True, ""
    except Exception as e:
        err = str(e)
        print(f"save_bookmark error: {err}")
        if "row-level security" in err.lower() or "rls" in err.lower() or "policy" in err.lower() or "42501" in err:
            return False, "RLS_BLOCKED"
        return False, err

def delete_bookmark_from_db(user_id: int, cache_id: str, question_index: int) -> bool:
    try:
        client = get_supabase()
        client.table('bookmarks').delete()\
            .eq('user_id', user_id).eq('cache_id', cache_id)\
            .eq('question_index', question_index).execute()
        return True
    except Exception as e:
        print(f"delete_bookmark error: {e}")
        return False

# ============================================================
# SECTION 7: TELEGRAM API HELPERS
# ============================================================

async def _tg_file_bytes(file_id: str) -> Optional[bytes]:
    print(f"[tg-file] start, file_id={file_id[:20]}..., BOT_TOKEN_set={bool(BOT_TOKEN)}")
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            # Step 1: getFile → path
            file_resp = await client.get(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",
                params={"file_id": file_id}
            )
            file_data = file_resp.json()
            if file_data.get('ok'):
                file_path = file_data['result']['file_path']
                # Step 2: Direct download from Telegram
                img_resp = await client.get(f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}")
                print(f"[tg-file] direct download status={img_resp.status_code}")
                if img_resp.status_code == 200 and img_resp.content:
                    return img_resp.content
    except Exception as e:
        print(f"[tg-file] EXCEPTION: {type(e).__name__}: {e}")
    print(f"[tg-file] FAILED — returning None for file_id={file_id[:20]}...")
    return None

async def _tg_send_message(chat_id: int, text: str, reply_to: int = None,
                           parse_mode: str = None) -> Optional[Dict]:
    if not chat_id:
        return None
    payload = {"chat_id": chat_id, "text": text}
    if reply_to:
        payload["reply_to_message_id"] = reply_to
        payload["allow_sending_without_reply"] = True
    if parse_mode:
        payload["parse_mode"] = parse_mode
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, json=payload)
            if r.status_code == 200:
                return r.json()
    except Exception as e:
        print(f"_tg_send_message error: {e}")
    return None

async def _send_web_challenge_comparison(receiver_id: int, sender_id: int, cache_id: str,
                                          r_correct: int, r_wrong: int, r_total: int, r_time: int):
    try:
        def _fetch():
            client = get_supabase()
            sr_ = client.table('results').select('*').eq('user_id', sender_id).eq('quiz_id', cache_id).order('created_at', desc=True).limit(1).execute()
            if not sr_.data:
                return None
            try:
                si_ = client.table('users').select('first_name').eq('user_id', sender_id).limit(1).execute()
                sn_ = si_.data[0]['first_name'] if si_.data else f"User#{sender_id}"
            except Exception:
                sn_ = f"User#{sender_id}"
            try:
                ri_ = client.table('users').select('first_name').eq('user_id', receiver_id).limit(1).execute()
                rn_ = ri_.data[0]['first_name'] if ri_.data else f"User#{receiver_id}"
            except Exception:
                rn_ = f"User#{receiver_id}"
            return sr_.data[0], sn_, rn_
        _res = await _db(_fetch)
        if not _res:
            return
        s, sender_name, recv_name = _res
        s_correct, s_wrong, s_total = s.get('correct', 0), s.get('wrong', 0), s.get('total', 0)
        s_mark, s_time = s.get('mark', 0), s.get('time_taken', 0)
        r_neg = r_wrong * NEGATIVE_MARK
        r_mark = r_correct - r_neg
        s_pct = round(s_correct / s_total * 100) if s_total else 0
        r_pct = round(r_correct / r_total * 100) if r_total else 0
        if r_mark > s_mark:
            verdict = f"🏆 {recv_name} জিতেছে!"
        elif s_mark > r_mark:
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
        await _tg_send_message(receiver_id, comp, parse_mode="HTML")
        await _tg_send_message(sender_id, comp, parse_mode="HTML")
    except Exception as e:
        print(f"Web challenge comparison error: {e}")

# ============================================================
# SECTION 8: AYATS & MOTIVATION
# ============================================================
_AYATS = [
    '🌙 "فَإِنَّ مَعَ الْعُسْرِ يُسْرًا"\n"নিশ্চয়ই কষ্টের সাথেই স্বস্তি আছে।"\n[সূরা আশ-শারহ ৯৪:৫]',
    '🌙 "لَا يُكَلِّفُ اللَّهُ نَفْسًا إِلَّا وُسْعَهَا"\n"আল্লাহ কাউকে তার সাধ্যের বাইরে বোঝা দেন না।"\n[সূরা বাকারা ২:২৮৬]',
    '🌙 "إِنَّ اللَّهَ مَعَ الصَّابِرِينَ"\n"নিশ্চয়ই আল্লাহ ধৈর্যশীলদের সাথে আছেন।"\n[সূরা বাকারা ২:১৫৩]',
    '🌙 "وَمَن يَتَوَكَّلْ عَلَى اللَّهِ فَهُوَ حَسْبُهُ"\n"যে আল্লাহর উপর ভরসা করে, তার জন্য তিনিই যথেষ্ট।"\n[সূরা তালাক ৬৫:৩]',
    '🌙 "وَقُل رَّبِّ زِدْنِي عِلْمًا"\n"হে আমার রব! আমার জ্ঞান বৃদ্ধি করে দিন।"\n[সূরা ত্বহা ২০:১১৪]',
    '🌙 "وَأَن لَّيْسَ لِلْإِنسَانِ إِلَّا مَا سَعَىٰ"\n"মানুষ তার চেষ্টার ফল ছাড়া কিছুই পায় না।"\n[সূরা নাজম ৫৩:৩৯]',
    '🌙 "إِن يَنصُرْكُمُ اللَّهُ فَلَا غَالِبَ لَكُمْ"\n"আল্লাহ যদি সাহায্য করেন, কেউ পরাজিত করতে পারবে না।"\n[সূরা আলে ইমরান ৩:১৬০]',
    '🌙 "لَا تَقْنَطُوا مِن رَّحْمَةِ اللَّهِ"\n"আল্লাহর রহমত থেকে নিরাশ হয়ো না।"\n[সূরা যুমার ৩৯:৫৩]',
    '🌙 "أَلَا بِذِكْرِ اللَّهِ تَطْمَئِنُّ الْقُلُوبُ"\n"আল্লাহর স্মরণেই হৃদয় প্রশান্ত হয়।"\n[সূরা রাদ ১৩:২৮]',
    '🌙 "إِنَّ اللَّهَ يُحِبُّ الْمُحْسِنِينَ"\n"নিশ্চয়ই আল্লাহ সৎকর্মশীলদের ভালোবাসেন।"\n[সূরা বাকারা ২:১৯৫]',
]

def _pick_feedback(correct: int, total: int) -> tuple:
    pct = (correct / total * 100) if total else 0
    if pct >= 80:
        msg = random.choice(['🏆 অসাধারণ! অনেক ভালো করেছো!', '🌟 দারুণ! তুমি সত্যিই প্রস্তুত!', '💪 বাহ! চমৎকার ফলাফল!'])
    elif pct >= 60:
        msg = random.choice(['✅ মোটামুটি ভালো! চেষ্টা চালিয়ে যাও!', '👍 ভালো হয়েছে! আরেকটু উন্নতি করতে পারবে!'])
    elif pct >= 40:
        msg = random.choice(['📚 আরো পড়তে হবে! হাল ছেড়ো না!', '💭 ঠিক আছে, নিয়মিত চর্চা করো!'])
    else:
        msg = random.choice(['💪 পড়া হয়নি! আবার পড়ে practice করো!', '🌱 শুরুটা কঠিনই হয়! লেগে থাকো!'])
    return msg, random.choice(_AYATS)

# ============================================================
# SECTION 9: FASTAPI APP
# ============================================================
app = FastAPI(title="ATLAS Exam Server", version="3.0")

# ============================================================
# SECTION 10: PROMPTS
# ============================================================
PROMPT_NEW_EXAM = """MCQ TYPE: Standard Easy
-সর্বনিম্ন ১৫ টি Mcq বানাতে হবে
-হাইলাইটেড টেক্সট priority পাবে
-টপিকের নাম/হেডলাইন/পেইজ থেকে MCQ না
-প্রশ্ন: ছোট, ১-২ লাইন
-অপশন: ৪টি, তথ্য দ্বারা পরিপূর্ণ, হ্যাঁ/না টাইপ না
-উত্তর: 0-3 index
-ব্যাখ্যা: Bengali, max 200 char
-Image এ যে ভাষায় content আছে সেই ভাষাতেই MCQ বানাবে
-JSON only: [{"question":"...","options":["A) ...","B) ...","C) ...","D) ..."],"answer":0,"explanation":"..."}]"""

# ── Creative (Srijonshil) prompts ──
PROMPT_KNOWLEDGE = """তুমি একজন অভিজ্ঞ বাংলাদেশি শিক্ষক। নিচের Image এর তথ্য থেকে "জ্ঞানমূলক প্রশ্ন" তৈরি করো (বাংলাদেশের সৃজনশীল পদ্ধতি অনুযায়ী)।

জ্ঞানমূলক প্রশ্নের শর্ত:
- সংজ্ঞা, নাম, সূত্র, সাল/তারিখ, আবিষ্কারক, উপাদান, শ্রেণিবিভাগ, বৈশিষ্ট্য, ধাপের নাম থেকে প্রশ্ন
- প্রশ্ন এক লাইনে, উত্তর এক লাইনে (সরাসরি তথ্যভিত্তিক)
- শুধুমাত্র Image-এর তথ্য ব্যবহার করবে, নিজে থেকে কিছু বানাবে না

কঠোর নিয়ম:
- যতগুলো সম্ভব জ্ঞানমূলক প্রশ্ন বানাও যেন কোনো গুরুত্বপূর্ণ তথ্য মিস না হয় (সর্বনিম্ন ৫, সর্বোচ্চ ৩০)
- Quality > Quantity, হাবিজাবি/আন্দাজী প্রশ্ন একদম নিষেধ
- তথ্য Image-এ না থাকলে প্রশ্ন বানাবে না

যদি Image-এ এত কম তথ্য থাকে যে ২টি অর্থপূর্ণ জ্ঞানমূলক প্রশ্নও বানানো যায় না, তবে JSON এ "error" key দাও:
{"error":"কেন পারছ না তা বাংলায় ব্যাখ্যা করো (কোন তথ্য নেই/পড়া যাচ্ছে না ইত্যাদি)"}

অন্যথায় JSON only:
{"items":[{"question":"...","answer":"..."}]}"""

PROMPT_COMPREHENSION = """তুমি একজন অভিজ্ঞ বাংলাদেশি শিক্ষক। নিচের Image এর তথ্য থেকে "অনুধাবনমূলক প্রশ্ন" তৈরি করো (বাংলাদেশের সৃজনশীল পদ্ধতি অনুযায়ী)।

অনুধাবনমূলক প্রশ্নের শর্ত (নিচের যেকোনো সম্পর্ক থাকতে হবে):
- কারণ → ফলাফল, গঠন → কাজ, প্রক্রিয়া → ফল, বৈশিষ্ট্য → গুরুত্ব, ঘটনা → প্রভাব, তুলনা, ব্যাখ্যাযোগ্য ধারণা

উত্তরের গঠন (২-৫ লাইন):
- ১ম লাইন: জ্ঞানমূলক (সংজ্ঞা/পরিচিতি)
- এরপর ১ লাইন গ্যাপ রেখে ২-৪ লাইন অনুধাবন/ব্যাখ্যা
- উত্তরে "\\n\\n" দিয়ে জ্ঞানমূলক অংশ ও ব্যাখ্যা আলাদা করবে

কঠোর নিয়ম:
- শুধুমাত্র Image-এর তথ্য (source-only ১০০%), নিজে থেকে কিছু বানাবে না
- যতগুলো সম্ভব অনুধাবনমূলক প্রশ্ন (সর্বনিম্ন ৫, সর্বোচ্চ ২৫), Quality > Quantity

যদি Image-এ সম্পর্ক/ব্যাখ্যার সুযোগসহ যথেষ্ট তথ্য না থাকে (২টি অর্থপূর্ণ প্রশ্নও নয়), তবে:
{"error":"কেন পারছ না বাংলায় ব্যাখ্যা করো"}

অন্যথায় JSON only:
{"items":[{"question":"...","answer":"...\\n\\n..."}]}"""

# ── Fallback prompts: guaranteed output (used only if primary attempt fails) ──
PROMPT_KNOWLEDGE_FALLBACK = """তুমি একজন অভিজ্ঞ বাংলাদেশি শিক্ষক। নিচের Image দেখে কমপক্ষে ৩টি "জ্ঞানমূলক প্রশ্ন" বানাও।
- Image-এ যা-ই থাকুক (টেক্সট, ছবি, ডায়াগ্রাম, সংখ্যা, শব্দ) তা থেকেই প্রশ্ন বানানোর চেষ্টা করো
- প্রশ্ন ও উত্তর ছোট ও সরাসরি রাখো
- একদম কিছু না থাকলেও Image-এ দৃশ্যমান বিষয়/বস্তু/শব্দ নিয়ে general knowledge প্রশ্ন বানাও
JSON only: {"items":[{"question":"...","answer":"..."}]}"""

PROMPT_COMPREHENSION_FALLBACK = """তুমি একজন অভিজ্ঞ বাংলাদেশি শিক্ষক। নিচের Image দেখে কমপক্ষে ৩টি "অনুধাবনমূলক প্রশ্ন" বানাও।
- Image-এ যা-ই থাকুক, তার সাথে সম্পর্কিত একটি ব্যাখ্যামূলক প্রশ্ন-উত্তর বানাও
- উত্তর ২-৩ লাইনে, প্রথম লাইনে সংজ্ঞা/পরিচিতি, পরের লাইনে ব্যাখ্যা ("\\n\\n" দিয়ে আলাদা)
- একদম কিছু না থাকলেও Image-এর বিষয়বস্তু নিয়ে general অনুধাবন প্রশ্ন বানাও
JSON only: {"items":[{"question":"...","answer":"...\\n\\n..."}]}"""

# ============================================================
# SECTION 11: API ROUTES
# ============================================================

@app.get("/health")
async def health():
    return PlainTextResponse("OK")

def _queue_pending_ids() -> list:
    client = get_supabase()
    r = (client.table('atlasbot_queue').select('id')
         .eq('status', 'pending').execute())
    return [row['id'] for row in (r.data or [])]

@app.get("/api/queue/pending")
async def queue_pending(resync: int = 0):
    """Count-only endpoint for the Muse pickup hook (5s poll, no row data).

    Served from in-memory state (queue_state) with ZERO DB queries; the DB
    is touched only to initialize after startup and to resync at most once
    per 10 minutes (or on explicit ?resync=1)."""
    import queue_state
    if queue_state.needs_resync(force=bool(resync)) and queue_state.begin_resync():
        try:
            ids = await _db(_queue_pending_ids)
            return {"pending": queue_state.finish_resync(ids), "source": "resync"}
        except Exception:
            queue_state.abort_resync()
    return {"pending": queue_state.pending_count(), "source": "memory"}

# Owner-managed queue key: QUEUE_KEY env var (Render dashboard > atlasbot-q4f4
# > Environment) is authoritative when set, so the owner can view/rotate it.
# Until then, fallback hash below matches the rotated key in Muse's local
# 600-perm file (~/.config/atlasbot/queue_key); the key value is never in repo.
_QUEUE_CLAIM_KEY_SHA256 = "fa5f76da6a05bf46d1a72a1513b905283ade066b2161d4861cf9460a3e69e30f"
# Muse-02 alternate-claim key (2026-12-18): separate key so Muse-01's key
# is never shared. QUEUE_KEY_2 env var on Render overrides the fallback hash.
_QUEUE_CLAIM_KEY2_SHA256 = "0d1100ccd3da26423566768a24224a5501731cd16f5dea96c487edfe84fc0f0e"


def _queue_agent(key: str):
    """Which agent this x-queue-key belongs to: 'Muse-01', 'Muse-02' or None.
    Alternate claiming is safe because claim is an atomic DB update guarded
    by status='pending' — whoever claims first owns the row."""
    import hashlib, hmac
    key = key or ""
    env_key = os.getenv("QUEUE_KEY", "").strip()
    if env_key and hmac.compare_digest(key, env_key):
        return "Muse-01"
    env_key2 = os.getenv("QUEUE_KEY_2", "").strip()
    if env_key2 and hmac.compare_digest(key, env_key2):
        return "Muse-02"
    # Muse-03..10 (mass-agent pool 2026-12-21): env-only keys, first-grab same rule.
    for n in range(3, 11):
        env_key_n = os.getenv(f"QUEUE_KEY_{n}", "").strip()
        if env_key_n and hmac.compare_digest(key, env_key_n):
            return f"Muse-{n:02d}"
    digest = hashlib.sha256(key.encode()).hexdigest()
    if not env_key and hmac.compare_digest(digest, _QUEUE_CLAIM_KEY_SHA256):
        return "Muse-01"
    if not env_key2 and hmac.compare_digest(digest, _QUEUE_CLAIM_KEY2_SHA256):
        return "Muse-02"
    return None


def _queue_key_ok(key: str) -> bool:
    return _queue_agent(key) is not None

def _rr_assigned(row, agent, now=None):
    """Round-robin serial assignment (2026-12-18, user request): odd queue
    ids -> Muse-01, even ids -> Muse-02. Fallback: pending >5s may be
    claimed by either agent (assigned agent down = no fail, no wait)."""
    # First-grab rule (2026-12-20 owner): whoever claims first works.
    # No odd/even turn; atomic pending->working update prevents duplicates,
    # and any future Muse agent added with its own key follows same rule.
    return True
    try:
        created = datetime.fromisoformat(
            str(row.get('created_at')).replace('Z', '+00:00'))
        age = ((now or datetime.now(timezone.utc)) - created).total_seconds()
        return age > 5
    except Exception:
        return False


PREREAD_PROMPT_TYPE = 'preread'
PREREAD_PENDING_TTL = 600  # 10 min: er por preread stale, claim na


def _is_preread(row) -> bool:
    # Single-job: type select hole prompt_type bodle jay, kind o image
    # hoy — tai preread phase sudhu prompt_type diye chena jay.
    return row.get('prompt_type') == PREREAD_PROMPT_TYPE


def _row_age_secs(row):
    try:
        created = datetime.fromisoformat(
            str(row.get('created_at')).replace('Z', '+00:00'))
        return (datetime.now(timezone.utc) - created).total_seconds()
    except Exception:
        return None


def _cached_mcqs_for(file_unique_id, prompt_type):
    """Exact MCQ cache (page+type) — thakle agent diye abar banano na,
    server nijei instant delivery debe (mass user, vinno somoy)."""
    if not file_unique_id or not prompt_type:
        return None
    try:
        r = (get_supabase().table('atlasbot_mcq_cache').select('mcqs')
             .eq('file_unique_id', file_unique_id)
             .eq('prompt_type', prompt_type).limit(1).execute())
        if r.data:
            raw = r.data[0]['mcqs']
            data = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(data, list) and data:
                return data
    except Exception:
        pass
    return None


def _claim_history_append(row, entry):
    """Claim audit history (2026-12-26, Queue #62): claimed_by/
    claimed_at recover+reclaim e overwrite hoye prothom claimer hariye
    jeto, tai ke atkechilo prove kora jeto na. Ekhon prottek claim/
    requeue eki atomic update ei claim_history te append hoy,
    first_claimed_by/at sudhu prothom claim e boshe. Audit claim flow
    bodlay na — sudhu evidence rakhe."""
    hist = row.get('claim_history')
    if isinstance(hist, str):
        try:
            hist = json.loads(hist)
        except Exception:
            hist = []
    if not isinstance(hist, list):
        hist = []
    return (hist + [entry])[-50:]


def _claim_audit_fields(row, agent_name, now_iso, phase):
    fields = {'claim_history': _claim_history_append(row, {
        'agent': agent_name, 'at': now_iso, 'phase': phase,
        'retry_count': int(row.get('retry_count') or 0)})}
    if not row.get('first_claimed_by'):
        fields['first_claimed_by'] = agent_name
        fields['first_claimed_at'] = now_iso
    return fields


def _strike_applies(row):
    """Agent abandon strike (owner strict, 2026-12-27, Queue #64):
    type select hoye thaka working row 75s recover hole claimer
    kaj chere diyeche — mcq_now peyeo hok ba na peye. Preread
    optional, strike na. Cache claim agent na, strike na."""
    return (not _is_preread(row)
            and row.get('claimed_by')
            and row.get('claimed_by') not in ('cache', 'cache-broadcast'))


def _requeue_audit_fields(row, event='recover_requeue'):
    entry = {
        'event': event,
        'at': datetime.now(timezone.utc).isoformat(),
        'previous_agent': row.get('claimed_by'),
        'retry_count': int(row.get('retry_count') or 0)}
    if _strike_applies(row):
        entry['strike_agent'] = row.get('claimed_by')
        entry['strike_until'] = (
            datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    return {'claim_history': _claim_history_append(row, entry)}


def _record_agent_strike(row):
    """Strike DB record: 30 minute reading/preread claim bondho,
    generating (recover howa) job nite parbe jate kaj atke na
    thake. Fail hole claim/recover atkabe na (best effort)."""
    if not _strike_applies(row):
        return
    agent = row['claimed_by']
    try:
        client = get_supabase()
        cur = (client.table('atlasbot_agent_strikes')
               .select('strike_count').eq('agent', agent)
               .limit(1).execute())
        count = int(cur.data[0]['strike_count']) + 1 if cur.data else 1
        client.table('atlasbot_agent_strikes').upsert({
            'agent': agent,
            'strike_until': (datetime.now(timezone.utc)
                             + timedelta(minutes=30)).isoformat(),
            'strike_count': count,
            'last_queue_id': row.get('id'),
            'updated_at': datetime.now(timezone.utc).isoformat(),
        }, on_conflict='agent').execute()
        print(f"agent strike: {agent} q{row.get('id')} count {count}")
    except Exception as e:
        print(f"agent strike record failed {agent}: {e}")


def _agent_struck(agent):
    """Strike cholche kina. Table/DB problem hole fail-open —
    strike check er jonno claim kokhono atkabe na."""
    try:
        r = (get_supabase().table('atlasbot_agent_strikes')
             .select('strike_until').eq('agent', agent)
             .limit(1).execute())
        if not r.data:
            return False
        until = datetime.fromisoformat(
            str(r.data[0]['strike_until']).replace('Z', '+00:00'))
        return until > datetime.now(timezone.utc)
    except Exception:
        return False


def _claim_one_queue_row(agent="Muse-01"):
    """Atomically claim one pending row, first-grab. Single-job design
    (owner 2026-12-22): ek image = ek job, reading -> generating phase.
    Real kaj age, preread pore. Leader/follower nai (owner 2026-12-22):
    sobai sobar kaj alada. Cache
    already thakle row ta _cached_mcqs shoho return hoy, handler agent
    charai delivery dey. Returns (row, reserved)."""
    client = get_supabase()
    r = (client.table('atlasbot_queue').select('*')
         .eq('status', 'pending').order('id').limit(50).execute())
    if not r.data:
        return None, False
    ordered = sorted(r.data, key=lambda row: (_is_preread(row), row['id']))
    file_ids = list({row.get('file_unique_id') for row in ordered
                     if row.get('file_unique_id')})
    others_by_file = {}
    if file_ids:
        try:
            act = (client.table('atlasbot_queue')
                   .select('id,user_id,prompt_type,status,phase,file_unique_id')
                   .in_('file_unique_id', file_ids)
                   .in_('status', ['pending', 'working', 'read_done'])
                   .execute())
            for o in (act.data or []):
                others_by_file.setdefault(o.get('file_unique_id'),
                                          []).append(o)
        except Exception:
            others_by_file = {}
    # Preread capacity cap (audit 2026-12-22): speculative pora jeno
    # sob agent atke real generating wait na koray. Global max 2
    # reading, ek agent max 1 reading — baki capacity real kajer.
    reading_working = 0
    my_reading = 0
    try:
        wk = (client.table('atlasbot_queue')
              .select('id,claimed_by,phase,prompt_type')
              .eq('status', 'working').execute())
        for o in (wk.data or []):
            if o.get('phase') == 'reading' or _is_preread(o):
                reading_working += 1
                if o.get('claimed_by') == agent:
                    my_reading += 1
    except Exception:
        pass
    reserved = False
    # Strike thakle ei agent reading/preread claim pabe na 30 min —
    # unreliable agent notun page dhore atke rakhte parbe na. Kintu
    # generating (recover howa) job nite parbe, kaj atke thakbe na.
    # Cache hit hole agent er kaj nai, instant delivery cholbe.
    _struck = _agent_struck(agent)
    for row in ordered:
        if _struck and (_is_preread(row)
                        or row.get('phase') == 'reading'):
            if _is_preread(row) or not _cached_mcqs_for(
                    row.get('file_unique_id'), row.get('prompt_type')):
                reserved = True
                continue
        others = [o for o in others_by_file.get(
            row.get('file_unique_id'), []) if o['id'] != row['id']]
        if _is_preread(row):
            if any(o.get('user_id') == row.get('user_id')
                   and o.get('prompt_type') != PREREAD_PROMPT_TYPE
                   and o.get('status') in ('pending', 'working')
                   for o in others):
                try:
                    client.table('atlasbot_queue').update({
                        'status': 'failed',
                        'done_at': datetime.now(timezone.utc).isoformat(),
                        'error': 'preread superseded by real row'}).eq(
                        'id', row['id']).eq('status', 'pending').execute()
                    import queue_state as _qs0
                    _qs0.note_left_pending(row['id'])
                except Exception:
                    pass
                continue
            if any(o.get('status') in ('working', 'read_done')
                   or o.get('prompt_type') != PREREAD_PROMPT_TYPE
                   for o in others):
                reserved = True
                continue
            if reading_working >= 2 or my_reading >= 1:
                reserved = True
                continue
            # Real kaj pending thakle preread claim ekdom na — student
            # wait kora MCQ age, pora pore (owner priority rule).
            if any(not _is_preread(o) for o in ordered):
                reserved = True
                continue
            age = _row_age_secs(row)
            if age is not None and age > PREREAD_PENDING_TTL:
                try:
                    client.table('atlasbot_queue').update({
                        'status': 'failed',
                        'done_at': datetime.now(timezone.utc).isoformat(),
                        'error': 'preread expired'}).eq(
                        'id', row['id']).eq('status', 'pending').execute()
                    import queue_state as _qs
                    _qs.note_left_pending(row['id'])
                except Exception:
                    pass
                continue
        else:
            # STRICT READER RESERVE (owner 2026-12-27): generating
            # phase e type select hoye thakle claim sudhu notes-reader
            # agent er jonno reserve — je claim koreche sei full sesh
            # korbe, haat-bodol na. Onno agent nite parbe sudhu reader
            # lease (50s, recover backstop) sesh hole. Cache hit hole
            # reserve lage na, instant delivery sobar age.
            _reader = row.get('claimed_by')
            if (_reader and _reader != agent
                    and _reader not in ('cache', 'cache-broadcast')
                    and row.get('phase') == 'generating'
                    and row.get('claimed_at')):
                try:
                    _age = (datetime.now(timezone.utc) - datetime.fromisoformat(
                        str(row['claimed_at']).replace('Z', '+00:00'))
                        ).total_seconds()
                except Exception:
                    _age = 999
                if _age < LEASE_TYPE_SELECTED_S:
                    if not _cached_mcqs_for(row.get('file_unique_id'),
                                            row.get('prompt_type')):
                        reserved = True
                        continue
        if not _rr_assigned(row, agent):
            reserved = True
            continue
        cached = None
        if not _is_preread(row):
            cached = _cached_mcqs_for(row.get('file_unique_id'),
                                      row.get('prompt_type'))
        now_iso = datetime.now(timezone.utc).isoformat()
        _phase = 'reading' if _is_preread(row) else 'generating'
        _claimer = 'cache' if cached else agent
        u = (client.table('atlasbot_queue')
             .update({'status': 'working', 'last_heartbeat_at': now_iso,
                      'claimed_at': now_iso,
                      'claimed_by': _claimer,
                      'phase': _phase,
                      **_claim_audit_fields(row, _claimer, now_iso,
                                            _phase)})
             .eq('id', row['id']).eq('status', 'pending').execute())
        if u.data:
            claimed = u.data[0]
            if cached:
                claimed['_cached_mcqs'] = cached
            elif not _is_preread(row) and row.get('file_unique_id'):
                try:
                    cx = (client.table('atlasbot_queue').update({
                        'status': 'failed',
                        'done_at': datetime.now(timezone.utc).isoformat(),
                        'error': 'preread superseded by real row'}).eq(
                        'file_unique_id', row['file_unique_id']).eq(
                        'user_id', row.get('user_id')).eq(
                        'prompt_type', PREREAD_PROMPT_TYPE).in_(
                        'status', ['pending', 'working']).execute())
                    if cx.data:
                        claimed['_cancelled_preread_ids'] = [
                            r['id'] for r in cx.data]
                except Exception:
                    pass
            return claimed, False
    return None, reserved


def _preread_notes_for(file_unique_id):
    """Saved preread notes for a page: memory stash first (zero DB),
    else atlasbot_mcq_cache prompt_type='preread'. None = notes nai,
    real row image diye normal kaj korbe (wait na)."""
    if not file_unique_id:
        return None
    try:
        import queue_state as _qs
        notes = _qs.get_preread_notes(file_unique_id)
        if notes:
            return notes
    except Exception:
        pass
    try:
        r = (get_supabase().table('atlasbot_mcq_cache').select('mcqs')
             .eq('file_unique_id', file_unique_id)
             .eq('prompt_type', PREREAD_PROMPT_TYPE).limit(1).execute())
        if r.data:
            raw = r.data[0]['mcqs']
            data = json.loads(raw) if isinstance(raw, str) else raw
            if isinstance(data, dict) and data.get('notes'):
                return str(data['notes'])
    except Exception as e:
        print(f"preread notes lookup failed: {e}")
    return None


def _claim_shrink(image_bytes: bytes, max_dim: int = 1408, quality: int = 82) -> bytes:
    """Speed: cap oversized document images before the agent reads them
    (vision models downscale internally anyway; smaller = faster read).
    Telegram photos are already <=1280px so they pass through untouched.
    1408 (not 1200) keeps dense Bengali page text clearly readable.
    Falls back to original bytes on any error."""
    try:
        if len(image_bytes) < 350_000:
            return image_bytes
        im = Image.open(BytesIO(image_bytes))
        if max(im.size) <= max_dim:
            im.close()
            return image_bytes
        im = im.convert("RGB")
        sc = max_dim / max(im.size)
        im = im.resize((max(1, int(im.size[0] * sc)),
                        max(1, int(im.size[1] * sc))), Image.LANCZOS)
        buf = BytesIO()
        im.save(buf, format="JPEG", quality=quality)
        im.close()
        return buf.getvalue()
    except Exception:
        return image_bytes

_QUEUE_NOTIFY_LOCKS = {}


async def _queue_group_notify(text: str):
    """Owner rule (2026-12-23): group topic 27 e EKTAl image message,
    tar caption ei sob stage edit hobe — claim account shoho. Alada
    text message ekdom na. Caption e queue, type, user, claim account,
    status thake; status line holo caller er text."""
    try:
        import re as _re
        m = _re.search(r"Queue #(\d+)", text)
        if not m:
            print(f"queue group notify skipped, no queue id: {text[:80]}")
            return
        qid = int(m.group(1))
        # Serialize stage edits per queue (Queue #63): claim/notes/done
        # notify tasks race korle purono stage done caption overwrite
        # korte pare. Lock e ekta kore edit, order thik thake.
        _lock = _QUEUE_NOTIFY_LOCKS.setdefault(qid, asyncio.Lock())
        async with _lock:
            await _queue_group_notify_locked(qid, text)
    except Exception as e:
        print(f"queue group notify failed: {e}")


async def _queue_group_notify_locked(qid: int, text: str):
    try:
        row = {}
        try:
            r = get_supabase().table('atlasbot_queue').select(
                'group_message_id,first_name,username,prompt_type,'
                'claimed_by,file_id,first_claimed_by,claim_history,'
                'retry_count,status').eq('id', qid).limit(1).execute()
            if r.data:
                row = r.data[0]
        except Exception as e:
            print(f"queue group notify row fetch q{qid}: {e}")
        who = row.get('first_name') or 'Student'
        if row.get('username'):
            who += f" (@{row['username']})"
        type_label = PROMPT_DISPLAY_NAMES.get(
            row.get('prompt_type'), row.get('prompt_type') or '')
        lines = [f"📥 Queue #{qid} — MCQ request"]
        if type_label and row.get('prompt_type') != 'preread':
            lines.append(f"📋 Type: {type_label}")
        lines.append(f"👤 {who}")
        # Claim audit caption (2026-12-26, Queue #62): normal
        # single-claim job e caption ager motoi simple. Sudhu
        # recover/retry hole prothom claimer caption eo theke jabe,
        # overwrite hoye hariye jabe na; done hole finisher line.
        _hist = row.get('claim_history')
        if isinstance(_hist, str):
            try:
                _hist = json.loads(_hist)
            except Exception:
                _hist = []
        if not isinstance(_hist, list):
            _hist = []
        _first = row.get('first_claimed_by')
        if not _first:
            for _e in _hist:
                if isinstance(_e, dict) and _e.get('agent'):
                    _first = _e['agent']
                    break
        _recovered = bool(
            int(row.get('retry_count') or 0) > 0
            or any(isinstance(_e, dict)
                   and str(_e.get('event') or '').endswith('_requeue')
                   for _e in _hist)
            or (_first and row.get('claimed_by')
                and _first != row['claimed_by']))
        if _recovered and _first:
            lines.append(
                f"🕘 Prothom claim: {_first} (atke chilo, recover)")
            if row.get('status') == 'done' and row.get('claimed_by'):
                lines.append(
                    f"✅ Sesh koreche: {row['claimed_by']}")
            elif row.get('claimed_by'):
                lines.append(f"🤖 Pore claim: {row['claimed_by']}")
            else:
                lines.append("🤖 Pore claim: opekkha...")
        elif row.get('claimed_by') and row['claimed_by'] not in (
                'cache', 'cache-broadcast'):
            lines.append(f"🤖 Claim: {row['claimed_by']}")
        for _e in _hist:
            if isinstance(_e, dict) and _e.get('strike_agent'):
                lines.append(
                    f"⚠️ Strike: {_e['strike_agent']} "
                    "(30 min reading claim bondho)")
                break
        lines.append(text)
        caption = "\n".join(lines)[:1024]
        gid = row.get('group_message_id')
        async with httpx.AsyncClient(timeout=15) as client:
            for attempt in range(3):
                if gid:
                    resp = await client.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageCaption",
                        json={"chat_id": -1005837164302,
                              "message_id": int(gid), "caption": caption})
                    try:
                        ok = resp.json().get('ok')
                        desc = resp.json().get('description', '')
                    except Exception:
                        ok, desc = False, resp.text[:120]
                    if ok or 'message is not modified' in desc:
                        return
                    print(f"queue group caption edit q{qid} try{attempt}: {desc}")
                    if 'message to edit not found' in desc:
                        gid = None  # image message nai, notun image pathao
                    else:
                        await asyncio.sleep(1 + attempt)
                        continue
                if not gid and row.get('file_id'):
                    # Group image ekhono jayni: image message tai pathao,
                    # alada text na. Porer sob update ei caption e edit.
                    resp = await client.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                        json={"chat_id": -1005837164302,
                              "message_thread_id": 27,
                              "photo": row['file_id'], "caption": caption})
                    try:
                        data = resp.json()
                    except Exception:
                        data = {}
                    if data.get('ok'):
                        new_gid = data['result']['message_id']
                        try:
                            get_supabase().table('atlasbot_queue').update(
                                {'group_message_id': new_gid}).eq(
                                'id', qid).execute()
                        except Exception:
                            pass
                        return
                    print(f"queue group photo send q{qid} try{attempt}: "
                          f"{data.get('description', resp.text[:120])}")
                    await asyncio.sleep(1 + attempt)
                else:
                    break
    except Exception as e:
        print(f"queue group notify failed: {e}")

async def _claim_image_b64(row) -> tuple:
    """(image_b64, prefetched): prefetched bytes from image receive if
    present, else Telegram getFile+download+shrink."""
    import queue_state
    prefetched = queue_state.get_prefetch_image(row.get('file_unique_id'))
    if prefetched:
        return base64.b64encode(prefetched).decode(), True
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            gf = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/getFile",
                json={"file_id": row['file_id']})
            file_path = gf.json()["result"]["file_path"]
            img = await client.get(
                f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}")
        shrunk = await _db(_claim_shrink, img.content)
        return base64.b64encode(shrunk).decode(), False
    except Exception as e:
        print(f"claim-download image fetch failed q{row['id']}: {e}")
        return None, False

@app.post("/api/queue/claim-download")
async def queue_claim_download(request: Request):
    """Hook fast path: claim up to `max` pending rows (default 1, cap 4)
    + return their images (base64) so wake agents start with images on
    disk. Multi-claim (2026-12-18 speed): simultaneous requests no longer
    stagger one-per-5s-poll. Key-protected; memory check first so empty
    polls never touch the DB (resync at most once per 10 min, same logic
    as /api/queue/pending). Response keeps legacy row/image_b64 fields
    (first row) plus rows=[{row,image_b64,prefetched}, ...]."""
    import queue_state
    agent = _queue_agent(request.headers.get("x-queue-key", ""))
    if not agent:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        body = {}
    max_claim = max(1, min(4, int((body or {}).get("max", 1) or 1)))
    # Long-poll (2026-12-19, like LMS AI queue): wait_ms>0 blocks on the
    # in-memory pending event until a click enqueues (wakes <100ms) or
    # the wait expires. Zero DB queries while waiting, zero tokens.
    wait_ms = max(0, min(25000, int((body or {}).get("wait_ms", 0) or 0)))
    deadline = time.monotonic() + wait_ms / 1000.0
    while queue_state.pending_count() == 0:
        if queue_state.needs_resync() and queue_state.begin_resync():
            # Same begin/finish resync as pending: one DB check, then
            # memory is trusted again for RESYNC_INTERVAL.
            try:
                ids = await _db(_queue_pending_ids)
                queue_state.finish_resync(ids)
            except Exception:
                queue_state.abort_resync()
        if queue_state.pending_count() > 0:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # Faka claim ei recover check: stuck row thakle requeue
            # hoye ekhoni claimable hobe, alada recover call er wait na.
            if await _maybe_recover_on_empty(agent):
                break
            return {"row": None, "rows": []}
        await asyncio.to_thread(queue_state.wait_pending, remaining)
    rows = []
    while len(rows) < max_claim:
        if rows and queue_state.pending_count() == 0:
            break
        row, reserved = await _db(_claim_one_queue_row, agent)
        if not row:
            if reserved and not rows and time.monotonic() < deadline:
                # Other agent's turn; long-poll until fallback (5s) or a
                # new request for this agent arrives.
                await asyncio.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
                continue
            if not rows and not reserved:
                queue_state.force_resync_next()
            break
        queue_state.note_left_pending(row['id'])
        if row.get('_cached_mcqs'):
            asyncio.create_task(_deliver_row_mcqs(
                row, row['_cached_mcqs'], agent,
                f"⚡ Queue #{row['id']} cache theke instant MCQ "
                f"deowa hoyeche\n👤 {row.get('first_name') or 'Student'}"))
            continue
        rows.append(row)
    # Adaptive collect window (2026-12-19 parallel speed): wake turns
    # serialize in the main surface, so clicks a few seconds apart each
    # waited a full agent turn (measured work 24/48/82/114s for 4
    # staggered students). If several images were uploaded in the last
    # minute a click burst is likely — hold up to 2.5s collecting more
    # pending rows into this claim so one wake spawns parallel
    # subagents. Lone student (1 recent upload): no hold, no delay.
    if rows and len(rows) < max_claim \
            and queue_state.recent_upload_count() >= 2:
        collect_deadline = time.monotonic() + 2.5
        while len(rows) < max_claim:
            if queue_state.pending_count() == 0:
                left = collect_deadline - time.monotonic()
                if left <= 0:
                    break
                await asyncio.to_thread(queue_state.wait_pending, left)
                if queue_state.pending_count() == 0:
                    break
            row, _res = await _db(_claim_one_queue_row, agent)
            if not row:
                break
            queue_state.note_left_pending(row['id'])
            if row.get('_cached_mcqs'):
                asyncio.create_task(_deliver_row_mcqs(
                    row, row['_cached_mcqs'], agent,
                    f"⚡ Queue #{row['id']} cache theke instant MCQ "
                    f"deowa hoyeche\n"
                    f"👤 {row.get('first_name') or 'Student'}"))
                continue
            rows.append(row)
    if not rows:
        # Pending chilo kintu claimable row nai (reserved/stuck) —
        # throttled recover check, requeue hole ekbar claim retry.
        if await _maybe_recover_on_empty(agent):
            row, _res = await _db(_claim_one_queue_row, agent)
            if row:
                queue_state.note_left_pending(row['id'])
                if row.get('_cached_mcqs'):
                    asyncio.create_task(_deliver_row_mcqs(
                        row, row['_cached_mcqs'], agent,
                        f"⚡ Queue #{row['id']} cache theke instant MCQ "
                        f"deowa hoyeche\n👤 {row.get('first_name') or 'Student'}"))
                else:
                    rows.append(row)
        if not rows:
            return {"row": None, "rows": []}
    for row in rows:
        _who = row.get('first_name') or 'Student'
        if row.get('username'):
            _who += f" (@{row['username']})"
        _retry = int(row.get('retry_count') or 0)
        if _is_preread(row):
            asyncio.create_task(_queue_group_notify(
                f"📖 {agent} claim koreche — page porche\n"
                f"👤 {_who}"))
        else:
            asyncio.create_task(_queue_group_notify(
                f"🤖 {agent} claim koreche — MCQ banacche\n"
                f"📋 Type: {PROMPT_DISPLAY_NAMES.get(row.get('prompt_type'), row.get('prompt_type'))}\n"
                f"👤 {_who}" + (f"\n♻️ Retry {_retry}/3" if _retry else "")))
            for _pid in row.get('_cancelled_preread_ids') or []:
                asyncio.create_task(_queue_group_notify(
                    f"📖🚫 Queue #{_pid} cancel — real Queue "
                    f"#{row['id']} ekjon e korche, eki page 2 jon "
                    f"porbe na।"))
    images = await asyncio.gather(*[_claim_image_b64(r) for r in rows])
    # Preread notes (2026-12-21): real row er sathe age pora notes diye
    # dao, MCQ banano druto hobe. Notes na thakle None — agent image
    # diye normal kaj korbe, wait na. Preread row nije notes pay na.
    notes_list = await asyncio.gather(*[
        _db(_preread_notes_for, r.get('file_unique_id'))
        if not _is_preread(r) else asyncio.sleep(0, result=None)
        for r in rows])
    keep = ('id', 'user_id', 'chat_id', 'username', 'first_name', 'kind',
            'file_id', 'file_unique_id', 'prompt_type', 'message_id',
            'created_at', 'claimed_at', 'retry_count', 'phase',
            'type_selected_at', 'first_claimed_by', 'first_claimed_at',
            'claim_history')
    out_rows = []
    for row, (image_b64, prefetched), preread_notes in zip(
            rows, images, notes_list):
        out = {k: row.get(k) for k in keep}
        out['is_preread'] = _is_preread(row)
        out['preread_notes'] = preread_notes
        # TRANSFER (owner 2026-12-31): recover/retry row notun agent
        # ekbare newly shuru korbe na — ager jon er page-pora data
        # (notes/image/type/history) instant transfer. Notes thakle
        # transfer_notes diye soja MCQ, image sudhu notes kom hole.
        _retry_n = int(row.get('retry_count') or 0)
        out['is_transfer'] = _retry_n > 0
        out['transfer_notes'] = preread_notes if _retry_n > 0 else None
        _hist = row.get('claim_history') or []
        _prev = None
        for _e in reversed(_hist if isinstance(_hist, list) else []):
            if isinstance(_e, dict) and _e.get('agent') and _e.get('agent') != agent:
                _prev = _e.get('agent'); break
        out['transfer_from'] = _prev if _retry_n > 0 else None
        # STRICT instruction (owner 2026-12-27): claim manei full
        # dayitto, deadline target 60s, next step clear.
        out['finish_deadline_seconds'] = 60
        if out['is_preread']:
            out['next'] = 'read_notes'
            out['instruction'] = ('Page poro, short notes finish pathao. '
                                  'Type select hoye gele response e '
                                  'next=mcq_now asbe — tokhon nijei MCQ '
                                  'finish, chere dio na.')
        else:
            out['next'] = 'mcq_now'
            out['instruction'] = ('Ekhoni MCQ baniye eki id te finish '
                                  'pathao. Je claim koreche sei full '
                                  'sesh korbe, haat-bodol na.')
            if out['is_transfer']:
                out['instruction'] += (
                    ' TRANSFER ROW: ager agent er pora data transfer '
                    'hoye esheche — transfer_notes thakle seta diye '
                    'soja MCQ banao, page newly poro na; image sudhu '
                    'notes kom/insufficient hole dekho. Type/history '
                    'claim ei ache.')
        # Caption usage numbers stashed by bot at enqueue (speed: deliver
        # needs no usage SQL query; absent -> deliver falls back).
        usage = queue_state.get_usage(row['id'])
        if usage:
            out['u_usage_count'] = usage.get('usage_count')
            out['u_daily_limit'] = usage.get('daily_limit')
            out['u_practice_count'] = usage.get('practice_count')
        out_rows.append({"row": out, "image_b64": image_b64,
                         "prefetched": prefetched})
    first = out_rows[0]
    return {"row": first["row"], "image_b64": first["image_b64"],
            "prefetched": first["prefetched"], "rows": out_rows,
            "agent": agent}

@app.post("/api/queue/progress-stop")
async def queue_progress_stop(request: Request):
    """Deliver fast path (2026-12-18): cancel+await the request's live
    progress caption task so the final caption edit lands immediately,
    no race-guard sleep. Key-protected; unknown qid is a harmless no-op
    (deliver then falls back to its old sleep)."""
    import queue_state
    agent = _queue_agent(request.headers.get("x-queue-key", ""))
    if not agent:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
        qid = int(body.get("queue_id"))
    except Exception:
        return JSONResponse({"error": "bad queue_id"}, status_code=400)
    stopped = await queue_state.stop_progress(qid)
    return {"ok": True, "queue_id": qid, "stopped": stopped}

# Stuck-wake recovery (claim-time based, 2026-12-18 speed): heartbeat is
# marked server-side at claim, agent spends no tool call on it. Normal
# claim->done measured ~61s, so a row still 'working' 100s after claim =
# stuck (launch hang or dead agent) -> re-queue retry_count+1, max 3, then
# fail with the old-style error caption. Duplicate delivery stays guarded
# in deliver (status + retry generation). Trade-off vs old two-tier
# (45s no-heartbeat): a launch hang is detected at 100s instead of 45s,
# but every healthy request saves the heartbeat round-trip. Hook calls
# recover at most every 15s; endpoint throttles to one DB check / 15s.
_RECOVER_LAST = 0.0
_RECOVER_GROUP_ID = -1005837164302
_RECOVER_TOPIC_ID = 27

# Lease (owner 2026-12-30, Queue #66 231s): type-selected working
# row 50s (owner 2026-12-31, 75 theke komano) — claimer atke gele student
# 180s wait korbe na. Preread/no-type reading 90s (student wait kore
# na, notes target 20s). Reader-reserve o 50s, recover er sathe match.
LEASE_TYPE_SELECTED_S = 50
LEASE_PREREAD_S = 90
# Type-select grace (owner approved 2026-12-31): student deri kore type
# select korle reader tokhono page porche — claimed_at purano holeo
# type select er ontoto 30s recover row steal korbe na, alive reader
# nijei one-step MCQ finish korar somoy pabe.
TYPE_SELECT_GRACE_S = 30

def _parse_ts(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except Exception:
        return None

def _recover_eligible(row, now):
    """Working row recover hobe kina. Lease: type-selected 50s,
    preread/no-type 90s (claimed_at theke). Type select er 30s grace:
    oi somoy recover na, alive reader er kaj kere newa hobe na."""
    claimed = _parse_ts(row.get('claimed_at'))
    if claimed is None:
        return False
    age = (now - claimed).total_seconds()
    lease = (LEASE_PREREAD_S
             if (_is_preread(row) or not row.get('type_selected_at'))
             else LEASE_TYPE_SELECTED_S)
    if age < lease:
        return False
    # Grace 50s lease ke defeat korbe na (owner 2026-12-31): grace
    # = min(30, lease - type_select_delay), mane deadline kokhono
    # claimed_at+50s er baire jabe na. Deri type select hole reader
    # baki somoy tai pabe, extra na.
    type_at = _parse_ts(row.get('type_selected_at'))
    if type_at is not None:
        delay = max(0.0, (type_at - claimed).total_seconds())
        grace = min(TYPE_SELECT_GRACE_S, max(0.0, lease - delay))
        if (now - type_at).total_seconds() < grace:
            return False
    return True

async def _maybe_recover_on_empty(agent):
    """Claim faka ele throttled recover check (owner approved
    2026-12-31, Queue #67: lease 75s holeo recover call deri te
    ~85s legechilo). /recover endpoint er eki 15s throttle share
    kore, tai DB check server-wide max ekbar/15s. Requeue hole
    caller sathe sathe claim retry kore — stuck row deri na.
    Returns requeued rows list (faka hole [])."""
    import queue_state, time as _time
    global _RECOVER_LAST
    now_mono = _time.monotonic()
    if now_mono - _RECOVER_LAST < 15:
        return []
    _RECOVER_LAST = now_mono
    try:
        requeued, failed = await _db(_recover_stuck_rows)
    except Exception as e:
        print(f"claim-empty recover check failed: {e}")
        return []
    for row in requeued:
        queue_state.note_enqueued(row['id'])
    if requeued or failed:
        try:
            await _recover_notify(requeued, failed, agent)
        except Exception as e:
            print(f"claim-empty recover notify failed: {e}")
    return requeued

def _recover_stuck_rows():
    client = get_supabase()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(seconds=LEASE_TYPE_SELECTED_S)).isoformat()
    r = (client.table('atlasbot_queue').select('*')
         .eq('status', 'working').lt('claimed_at', cutoff)
         .order('id').limit(10).execute())
    requeued, failed = [], []
    for row in (r.data or []):
        # Lease + type-select grace: preread/no-type 90s, type-selected
        # 50s, ar type select er 30s grace e alive reader steal na.
        if not _recover_eligible(row, now):
            continue
        if _is_preread(row) or row.get('phase') == 'reading':
            if not _is_preread(row):
                # Pora stuck, kintu student type select kore wait
                # korche — generating phase e requeue, fail na.
                try:
                    u = (client.table('atlasbot_queue').update({
                        'status': 'pending', 'phase': 'generating',
                        'claimed_at': None, 'claimed_by': None,
                        'retry_count': int(row.get('retry_count') or 0) + 1,
                        **_requeue_audit_fields(row)})
                        .eq('id', row['id']).eq('status', 'working')
                        .eq('claimed_at', row['claimed_at']).execute())
                    if u.data:
                        _record_agent_strike(row)
                        requeued.append(u.data[0])
                except Exception:
                    pass
                continue
            # Preread optional: stuck hole chupchap failed, requeue na,
            # student ke error caption na (real flow normal cholbe).
            try:
                client.table('atlasbot_queue').update({
                    'status': 'failed',
                    'done_at': datetime.now(timezone.utc).isoformat(),
                    'error': 'preread stuck'}).eq(
                    'id', row['id']).eq('status', 'working').eq(
                    'claimed_at', row['claimed_at']).execute()
            except Exception:
                pass
            continue
        retries = int(row.get('retry_count') or 0)
        try:
            if retries >= 3:
                u = (client.table('atlasbot_queue')
                     .update({'status': 'failed',
                              'done_at': datetime.now(timezone.utc).isoformat(),
                              'error': 'MCQ বানাতে সমস্যা হয়েছে, আবার চেষ্টা করুন।'})
                     .eq('id', row['id']).eq('status', 'working')
                     .eq('claimed_at', row['claimed_at']).execute())
                if u.data:
                    _record_agent_strike(row)
                    failed.append(row)
            else:
                u = (client.table('atlasbot_queue')
                     .update({'status': 'pending', 'claimed_at': None,
                              'last_heartbeat_at': None,
                              'retry_count': retries + 1,
                              **_requeue_audit_fields(row)})
                     .eq('id', row['id']).eq('status', 'working')
                     .eq('claimed_at', row['claimed_at']).execute())
                if u.data:
                    _record_agent_strike(row)
                    requeued.append(u.data[0])
        except Exception as e:
            print(f"recover row {row.get('id')} failed: {e}")
    # Read_done expire: type select na hole 5 min por job sesh,
    # notes cache e thake, pore select hole notun job notes pabe.
    try:
        client.table('atlasbot_queue').update({
            'status': 'failed', 'phase': 'failed',
            'done_at': now.isoformat(), 'error': 'read_expired'}).eq(
            'status', 'read_done').lt(
            'created_at', (now - timedelta(minutes=5)).isoformat()
            ).execute()
    except Exception:
        pass
    # Preread notes cleanup (best effort): 24 ghontar purono notes muche
    # dao, cache table boro hobe na. created_at na thakle chupchap skip.
    try:
        cutoff_old = (now - timedelta(days=1)).isoformat()
        client.table('atlasbot_mcq_cache').delete().eq(
            'prompt_type', PREREAD_PROMPT_TYPE).lt(
            'created_at', cutoff_old).execute()
    except Exception:
        pass
    return requeued, failed

async def _recover_notify(requeued, failed, agent="Muse-01"):
    """Recover update o eki image caption e edit, alada message na."""
    for row in requeued:
        await _queue_group_notify(
            f"♻️ Queue #{row['id']} stuck chilo — re-queue kora hoyeche "
            f"(retry {row.get('retry_count')}/3), ager pora data shoho notun agent claim korbe।")
    for row in failed:
        if row.get('message_id'):
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    await client.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageCaption",
                        json={"chat_id": int(row['chat_id']),
                              "message_id": int(row['message_id']),
                              "caption": "❌ MCQ বানাতে সমস্যা হয়েছে, আবার চেষ্টা করুন।",
                              "reply_markup": {"inline_keyboard": [[
                                  {"text": "🔄 Send Again",
                                   "callback_data": f"genmcq_{row['prompt_type']}"}]]}})
            except Exception as e:
                print(f"recover student caption q{row['id']}: {e}")
        await _queue_group_notify(
            f"❌ Queue #{row['id']} failed — 3 retry-r poro hoyni, "
            f"student-ke error deowa hoyeche।")

@app.post("/api/queue/recover")
async def queue_recover(request: Request):
    """Re-queue stuck rows (type-selected >50s, preread >90s from claim, last safety). Key-protected, throttled 15s."""
    import queue_state, time as _time
    global _RECOVER_LAST
    agent = _queue_agent(request.headers.get("x-queue-key", ""))
    if not agent:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    now = _time.monotonic()
    if now - _RECOVER_LAST < 15:
        return {"skipped": True, "requeued": [], "failed": []}
    _RECOVER_LAST = now
    try:
        requeued, failed = await _db(_recover_stuck_rows)
    except Exception as e:
        # DB permission/RLS bhanga thakle age bare 500 asto, karon bojha
        # jeto na (2026-12-24: atlasbot_queue anon grant nai + RLS on,
        # tai recover select 42501 diye 500 hoto; grant+RLS fix DB te).
        import traceback; traceback.print_exc()
        return JSONResponse(
            {"error": "recover_failed", "detail": str(e)[:300]},
            status_code=500)
    for row in requeued:
        queue_state.note_enqueued(row['id'])
    if requeued or failed:
        try:
            await _recover_notify(requeued, failed, agent)
        except Exception as e:
            print(f"recover notify failed: {e}")
    return {"skipped": False,
            "requeued": [r['id'] for r in requeued],
            "failed": [r['id'] for r in failed]}

# ── Queue finish (2026-12-18 alternate claim): key-protected delivery so
# Muse-02 (own key) can complete a claimed row exactly like Muse-01:
# save MCQ set, final caption + keyboard + pin, cache, mark done, group
# update. Without this, a Muse-02 claim would stay 'working' and recover
# would re-queue it after 100s (duplicate delivery risk).
def _finish_clean_mcqs(mcqs):
    """Validate + clean + balance correct-answer positions across options
    (answers must rotate A/B/C/D, never cluster in one option)."""
    import re as _re
    if not isinstance(mcqs, list) or not (1 <= len(mcqs) <= 200):
        raise ValueError("mcqs must be a list of 1-200 items")
    letter = {'A': 0, 'B': 1, 'C': 2, 'D': 3, 'ক': 0, 'খ': 1, 'গ': 2, 'ঘ': 3}
    cleaned = []
    for m in mcqs:
        if not isinstance(m, dict):
            raise ValueError("each mcq must be an object")
        q = str(m.get('question') or '').strip()
        opts = m.get('options')
        if not q or not isinstance(opts, list) or len(opts) != 4:
            raise ValueError("each mcq needs question + exactly 4 options")
        opts = [_re.sub(r'^\s*(?:[A-Da-dকখগঘ]\s*[).:：-]\s*)', '', str(o)).strip()
                for o in opts]
        if any(not o for o in opts):
            raise ValueError("options must be non-empty")
        ans = m.get('answer')
        if isinstance(ans, str):
            ans = letter.get(ans.strip().upper().rstrip('.):'), -1)
        try:
            ans = int(ans)
        except (TypeError, ValueError):
            ans = -1
        if not (0 <= ans < 4):
            raise ValueError("answer must be 0-3")
        cleaned.append({'question': q, 'options': opts, 'answer': ans,
                        'explanation': str(m.get('explanation') or '').strip()})
    # Balanced target positions: counts differ by at most 1, order shuffled,
    # never the same position three times in a row when avoidable.
    targets = [i % 4 for i in range(len(cleaned))]
    random.shuffle(targets)
    for i in range(2, len(targets)):
        if targets[i] == targets[i-1] == targets[i-2]:
            for j in range(i+1, len(targets)):
                if targets[j] != targets[i]:
                    targets[i], targets[j] = targets[j], targets[i]
                    break
    for m, target in zip(cleaned, targets):
        correct = m['options'][m['answer']]
        rest = [o for k, o in enumerate(m['options']) if k != m['answer']]
        random.shuffle(rest)
        new_opts = rest[:target] + [correct] + rest[target:]
        m['options'] = new_opts
        m['answer'] = target
    return cleaned


def _finish_mark_done(row, mcqs, save_cache=True):
    """Sync DB part of delivery. Returns (quiz_id, caption, keyboard) or
    (None, None, None) if the row is no longer 'working' (duplicate guard).
    Marks the row done BEFORE the caption edit (progress-task race guard)."""
    client = get_supabase()
    quiz_id = uuid.uuid4().hex[:16]
    # Fetch user data in parallel with the DB writes below (speed).
    import threading
    _user_box = {}
    def _fetch_user():
        try:
            _user_box['user'] = get_user_data(row.get('user_id')) or {}
        except Exception:
            _user_box['user'] = {}
    _ut = threading.Thread(target=_fetch_user, daemon=True)
    _ut.start()
    client.table('mcqs').upsert({
        'quiz_id': quiz_id, 'user_id': row.get('user_id'),
        'mcqs': json.dumps(mcqs, ensure_ascii=False),
        'source_type': 'image', 'prompt_type': row.get('prompt_type') or 'prompt_1',
        'image_file_id': row.get('file_id'), 'chat_id': row.get('chat_id'),
        'message_id': row.get('message_id'),
        'created_at': datetime.now(BD_TZ).isoformat(),
    }, on_conflict='quiz_id').execute()
    # Cache for instant reuse on same page+type (best effort, background
    # thread so it never delays student delivery).
    if save_cache and row.get('file_unique_id'):
        def _cache_save():
            try:
                payload = {
                    'file_unique_id': row['file_unique_id'],
                    'prompt_type': row.get('prompt_type') or 'prompt_1',
                    'mcqs': json.dumps(mcqs, ensure_ascii=False),
                }
                # Near-duplicate fingerprint from prefetched page bytes
                # (background thread; absent bytes -> exact cache only).
                try:
                    import page_fp, queue_state as _qs
                    _img = _qs.get_prefetch_image(row['file_unique_id'])
                    _ph = page_fp.encode(page_fp.fingerprint(_img)) if _img else None
                    if _ph:
                        payload['phash'] = _ph
                except Exception:
                    pass
                get_supabase().table('atlasbot_mcq_cache').upsert(
                    payload, on_conflict='file_unique_id,prompt_type').execute()
            except Exception as e:
                print(f"queue finish cache save failed q{row.get('id')}: {e}")
        import threading
        threading.Thread(target=_cache_save, daemon=True).start()
    # Duplicate guard: claim snapshot er claimed_by milei done hobe —
    # recover/requeue er por onno agent nile purono reader done korte
    # parbe na. Cache row te claimed_by 'cache'/'cache-broadcast'
    # snapshot ei thake, tai cache delivery bhangbe na.
    q = (client.table('atlasbot_queue')
         .update({'status': 'done', 'phase': 'done',
                  'mcq_count': len(mcqs),
                  'done_at': datetime.now(timezone.utc).isoformat()})
         .eq('id', row['id']).eq('status', 'working'))
    if row.get('claimed_by'):
        q = q.eq('claimed_by', row['claimed_by'])
    u = q.execute()
    if not u.data:
        return None, None, None
    _ut.join(timeout=10)
    user = _user_box.get('user') or {}
    type_label = PROMPT_DISPLAY_NAMES.get(row.get('prompt_type'),
                                          row.get('prompt_type') or '')
    elapsed = None
    try:
        created = datetime.fromisoformat(str(row.get('created_at')).replace('Z', '+00:00'))
        elapsed = (datetime.now(timezone.utc) - created).total_seconds()
    except Exception:
        pass
    caption = (f"🌟 স্বাগতম প্রিয় শিক্ষার্থী {row.get('first_name') or 'Student'}..!\n"
               f"🚀 Today Practice No: {int(user.get('practice_count') or 1):02d}\n"
               f"✅ Total MCQ: {len(mcqs)}\n📋 Type: {type_label}"
               + (f"\n⏱️ সময় লেগেছে: {elapsed:.1f}s" if elapsed else "")
               + f"\n\n📊 আজকের ব্যবহার: {user.get('usage_count') or 0}"
                 f"/{user.get('daily_limit') or 5}")
    uid = row.get('user_id') or 0
    keyboard = {"inline_keyboard": [
        [{"text": "📊 Poll Solve", "callback_data": f"poll_{quiz_id}"},
         {"text": "📝 Quiz Solve", "callback_data": f"quiz_{quiz_id}"}],
        [{"text": "🌐 Website Exam",
          "url": f"{PUBLIC_BASE_URL}/exam/{quiz_id}?uid={uid}"}],
        [{"text": "🔗 Share & Challenge Your Friend",
          "url": f"https://t.me/share/url?url=https://t.me/atlasprepbot"
                 f"?start=quiz_{quiz_id}_c{uid}&text=🔥 ATLAS Quiz Challenge!"}],
    ]}
    store_exam(quiz_id, mcqs, topic=type_label,
               image_file_id=row.get('file_id') or '',
               chat_id=row.get('chat_id'), message_id=row.get('message_id'),
               prompt_type=row.get('prompt_type') or 'prompt_1')
    return quiz_id, caption, keyboard



async def _deliver_row_mcqs(row, mcqs, agent, group_text,
                            save_cache=True):
    """Ek job er MCQ delivery: done mark (duplicate guard), caption,
    pin, group update. Agent finish, cache claim ar follower broadcast
    sob ek rasta diye jay — delivery ekbar e hoy."""
    quiz_id, caption, keyboard = await _db(
        _finish_mark_done, row, mcqs, save_cache)
    if not quiz_id:
        return None
    import queue_state as _qs
    await _qs.stop_progress(int(row['id']))
    _qs.note_left_pending(row['id'])
    if row.get('message_id'):
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                await client.post(
                    f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageCaption",
                    json={"chat_id": int(row['chat_id']),
                          "message_id": int(row['message_id']),
                          "caption": caption, "reply_markup": keyboard})
            async def _pin():
                try:
                    async with httpx.AsyncClient(timeout=15) as c2:
                        await c2.post(
                            f"https://api.telegram.org/bot{BOT_TOKEN}/pinChatMessage",
                            json={"chat_id": int(row['chat_id']),
                                  "message_id": int(row['message_id']),
                                  "disable_notification": True})
                except Exception:
                    pass
            asyncio.create_task(_pin())
        except Exception as e:
            print(f"queue deliver caption q{row['id']}: {e}")
    # Done update eki image caption ei edit hobe, alada message na;
    # await kore order nishchit (lock shoho).
    await _queue_group_notify(group_text)
    return quiz_id


async def _broadcast_followers(row, mcqs, agent):
    """Mass user: eki page+type er follower ra leader er jonno wait
    korchilo — leader sesh, ekhon sobaike cache theke instant delivery,
    keu duplicate generate korbe na."""
    if not row.get('file_unique_id'):
        return
    def _fetch_followers():
        r = (get_supabase().table('atlasbot_queue').select('*')
             .eq('file_unique_id', row['file_unique_id'])
             .eq('prompt_type', row.get('prompt_type'))
             .eq('status', 'pending').neq('id', row['id'])
             .order('id').limit(50).execute())
        return r.data or []
    try:
        followers = await _db(_fetch_followers)
    except Exception as e:
        print(f"broadcast fetch failed q{row['id']}: {e}")
        return
    for f in followers:
        def _claim_follower(f=f):
            now_iso = datetime.now(timezone.utc).isoformat()
            u = (get_supabase().table('atlasbot_queue')
                 .update({'status': 'working', 'phase': 'generating',
                          'claimed_by': 'cache-broadcast',
                          'claimed_at': now_iso,
                          'last_heartbeat_at': now_iso,
                          **_claim_audit_fields(f, 'cache-broadcast',
                                                now_iso, 'generating')})
                 .eq('id', f['id']).eq('status', 'pending').execute())
            return u.data[0] if u.data else None
        try:
            claimed = await _db(_claim_follower)
        except Exception:
            claimed = None
        if not claimed:
            continue
        await _deliver_row_mcqs(
            claimed, [dict(m) for m in mcqs], agent,
            f"⚡ Queue #{claimed['id']} cache theke instant MCQ "
            f"deowa hoyeche (ek page ekbar banano)\n"
            f"👤 {claimed.get('first_name') or 'Student'}",
            save_cache=False)

@app.post("/api/queue/finish")
async def queue_finish(request: Request):
    """Complete a claimed queue row. Body: {id, status: done|failed,
    mcqs: [...] (done), error: str (failed)}. Key-protected; either agent
    key works, group update carries that agent's name."""
    agent = _queue_agent(request.headers.get("x-queue-key", ""))
    if not agent:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad json"}, status_code=400)
    qid = body.get('id')
    status = body.get('status')
    if not qid or status not in ('done', 'failed'):
        return JSONResponse({"error": "id + status done|failed required"},
                            status_code=400)

    def _fetch_row():
        r = (get_supabase().table('atlasbot_queue').select('*')
             .eq('id', qid).limit(1).execute())
        return r.data[0] if r.data else None

    row = await _db(_fetch_row)
    if not row:
        return JSONResponse({"error": "queue row not found"}, status_code=404)
    if row.get('status') != 'working':
        return JSONResponse({"error": f"row is {row.get('status')}, not working"},
                            status_code=409)
    # Duplicate guard (2026-12-26): row onno agent er claim e thakle
    # purono reader/agent finish kore ultate parbe na — 409, stop.
    # claimed_by faka legacy row ager motoi cholbe. Cache delivery
    # server er bhetor diye jay, ei endpoint diye na, tai bhangbe na.
    if row.get('claimed_by') and row['claimed_by'] != agent:
        return JSONResponse(
            {"error": "row claimed by another agent"}, status_code=409)

    if status == 'failed':
        err = str(body.get('error') or 'MCQ বানাতে সমস্যা হয়েছে, আবার চেষ্টা করুন।')
        reading = (_is_preread(row) or row.get('phase') == 'reading')
        if reading and not _is_preread(row):
            def _requeue_generating():
                q = (get_supabase().table('atlasbot_queue')
                     .update({'status': 'pending', 'phase': 'generating',
                              'claimed_at': None, 'claimed_by': None,
                              'error': None,
                              **_requeue_audit_fields(
                                  row, 'reading_fail_requeue')})
                     .eq('id', qid).eq('status', 'working'))
                if row.get('claimed_by'):
                    q = q.eq('claimed_by', agent)
                return bool(q.execute().data)
            if not await _db(_requeue_generating):
                return JSONResponse({"error": "row no longer working"},
                                    status_code=409)
            import queue_state as _qs2
            _qs2.note_enqueued(int(qid))
            asyncio.create_task(_queue_group_notify(
                f"📖 {agent} Queue #{qid} pora fail — MCQ normal "
                f"flow te hobe, student wait korche।"))
            return {"ok": True, "id": qid, "status": "pending",
                    "agent": agent, "requeued": True}

        def _mark_failed():
            q = (get_supabase().table('atlasbot_queue')
                 .update({'status': 'failed', 'phase': 'failed',
                          'done_at': datetime.now(timezone.utc).isoformat(),
                          'error': err})
                 .eq('id', qid).eq('status', 'working'))
            if row.get('claimed_by'):
                q = q.eq('claimed_by', agent)
            return bool(q.execute().data)

        if not await _db(_mark_failed):
            return JSONResponse({"error": "row no longer working"}, status_code=409)
        import queue_state as _qs2
        await _qs2.stop_progress(int(qid))
        if _is_preread(row):
            asyncio.create_task(_queue_group_notify(
                f"📖 {agent} Queue #{qid} pora fail — notes holo na, "
                f"type select hole normal flow te MCQ hobe।"))
            return {"ok": True, "id": qid, "status": "failed",
                    "agent": agent, "preread": True}
        if row.get('message_id'):
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    await client.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageCaption",
                        json={"chat_id": int(row['chat_id']),
                              "message_id": int(row['message_id']),
                              "caption": f"❌ {err}",
                              "reply_markup": {"inline_keyboard": [[
                                  {"text": "🔄 Send Again",
                                   "callback_data": f"genmcq_{row['prompt_type']}"}]]}})
            except Exception as e:
                print(f"queue finish fail caption q{qid}: {e}")
        asyncio.create_task(_queue_group_notify(
            f"❌ {agent} Queue #{qid} failed — student-কে error দেওয়া হয়েছে।"))
        return {"ok": True, "id": qid, "status": "failed", "agent": agent}

    # One-step finish (owner 2026-12-26): reader porar somoy type
    # select hoye gele (prompt_type ar preread na, phase reading)
    # reader nijei direct mcqs finish korte parbe — alada notes
    # finish + abar generating claim er gap nai. claimed_by guard
    # upore ache, tai onno agent er row finish hobe na. Type select
    # na hole prompt_type preread thake, tokhon notes finish/read_done.
    _notes_raw = body.get('notes')
    if not _notes_raw:
        _raw = body.get('mcqs')
        if isinstance(_raw, dict):
            _notes_raw = _raw.get('notes')
        elif isinstance(_raw, str):
            _notes_raw = _raw
    if _is_preread(row) or _notes_raw:
        notes = str(_notes_raw or '').strip()[:12000]
        if not notes:
            return JSONResponse({"error": "preread notes required"},
                                status_code=400)
        def _save_notes():
            if row.get('file_unique_id'):
                get_supabase().table('atlasbot_mcq_cache').upsert({
                    'file_unique_id': row['file_unique_id'],
                    'prompt_type': PREREAD_PROMPT_TYPE,
                    'mcqs': json.dumps({'notes': notes},
                                       ensure_ascii=False),
                }, on_conflict='file_unique_id,prompt_type').execute()
            return True
        try:
            await _db(_save_notes)
        except Exception as e:
            print(f"preread notes cache save failed q{qid}: {e}")
        try:
            import queue_state as _qs4
            _qs4.note_preread_notes(row.get('file_unique_id'), notes)
        except Exception:
            pass

        def _transition(cur):
            if cur.get('prompt_type') == PREREAD_PROMPT_TYPE:
                upd = {'status': 'read_done', 'phase': 'read_done',
                       'error': None}
                nxt = 'read_done'
            else:
                # SERVER-ENFORCED ONE-STEP (owner 2026-12-27, Queue
                # #63): type select hoye geche, notes finish ele row
                # pending te chere dewa hobe na — onno agent claim
                # kore haat-bodol gap hobe na. Row working thakbe
                # eki agent er kache, phase generating, response e
                # next=mcq_now: agent sathe sathe eki row te MCQ
                # finish pathabe. Agent chere gele 50s recover
                # backstop ager motoi.
                _now = datetime.now(timezone.utc).isoformat()
                upd = {'status': 'working', 'phase': 'generating',
                       'claimed_at': _now,
                       'last_heartbeat_at': _now,
                       'claimed_by': agent, 'error': None,
                       'claim_history': _claim_history_append(cur, {
                           'event': 'one_step_mcq_now', 'agent': agent,
                           'at': _now,
                           'retry_count': int(cur.get('retry_count')
                                              or 0)})}
                nxt = 'mcq_now'
            q = (get_supabase().table('atlasbot_queue').update(upd)
                 .eq('id', qid).eq('status', 'working')
                 .eq('prompt_type', cur.get('prompt_type')))
            if cur.get('claimed_by'):
                q = q.eq('claimed_by', agent)
            return nxt if q.execute().data else None

        nxt = await _db(_transition, row)
        if not nxt:
            row2 = await _db(_fetch_row)
            if row2 and row2.get('status') == 'working':
                nxt = await _db(_transition, row2)
                row = row2
        if not nxt:
            return JSONResponse({"error": "row no longer working"},
                                status_code=409)
        if nxt == 'mcq_now':
            asyncio.create_task(_queue_group_notify(
                f"📖✅ {agent} Queue #{qid} page pora sesh — ekhon "
                f"nijei MCQ banacche\n"
                f"👤 {row.get('first_name') or 'Student'}"))
            return {"ok": True, "id": qid, "status": "working",
                    "next": "mcq_now", "agent": agent,
                    "prompt_type": row.get('prompt_type'),
                    "preread": True, "notes_chars": len(notes),
                    "finish_deadline_seconds": 60,
                    "instruction": "Type select hoye geche. Row tumar "
                    "kachei working ache — 60 second er moddhe eki id "
                    "te MCQ finish pathao, chere dio na. Je claim "
                    "koreche sei full sesh korbe, haat-bodol na."}
        else:
            asyncio.create_task(_queue_group_notify(
                f"📖✅ {agent} Queue #{qid} page pora sesh — notes "
                f"ready, type select er wait\n"
                f"👤 {row.get('first_name') or 'Student'}"))
        return {"ok": True, "id": qid, "status": nxt, "agent": agent,
                "preread": True, "notes_chars": len(notes)}

    try:
        mcqs = _finish_clean_mcqs(body.get('mcqs'))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    quiz_id = await _deliver_row_mcqs(
        row, mcqs, agent,
        f"✅ {agent} Queue #{qid} done — {len(mcqs)}টা MCQ পাঠানো হয়েছে\n"
        f"👤 {row.get('first_name') or 'Student'}")
    if not quiz_id:
        return JSONResponse({"error": "row no longer working"}, status_code=409)
    return {"ok": True, "id": qid, "status": "done", "agent": agent,
            "quiz_id": quiz_id, "mcq_count": len(mcqs)}

@app.get("/exam/{cache_id}", response_class=HTMLResponse)
async def serve_exam(cache_id: str, uid: int = 0, name: str = "", challenger: int = 0):
    data = (await _db(_get_exam, cache_id))
    if not data:
        return HTMLResponse(_not_found_html(), status_code=404)
    user_name = (name or "").strip()
    return HTMLResponse(generate_exam_html(cache_id, data, uid, user_name, challenger))

@app.get("/api/exam/{cache_id}")
async def api_exam(cache_id: str):
    data = (await _db(_get_exam, cache_id))
    if not data:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return {
        "mcqs": data["mcqs"],
        "topic": data.get("topic", "ATLAS Exam"),
        "page": data.get("page", 1),
        "tag": data.get("tag", ""),
        "image_file_id": data.get("image_file_id", ""),
        "is_new_gen": data.get("is_new_gen", False),
        "chat_id": data.get("chat_id"),
        "message_id": data.get("message_id"),
        "prompt_type": data.get("prompt_type", "prompt_1"),
    }

@app.get("/api/tg-image/{file_id}")
async def api_tg_image(file_id: str):
    raw = await _tg_file_bytes(file_id)
    if not raw:
        return PlainTextResponse("image unavailable", status_code=404)
    ct = "image/jpeg"
    if raw[:8].startswith(b"\x89PNG"):
        ct = "image/png"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        ct = "image/webp"
    return Response(content=raw, media_type=ct, headers={"Cache-Control": "public, max-age=3600"})

@app.post("/api/exam/result")
async def api_result(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    cache_id = body.get("cache_id", "")
    user_id = int(body.get("user_id", 0) or 0)
    user_name = (body.get("user_name") or "Student").strip()[:40]
    correct = int(body.get("correct", 0))
    wrong = int(body.get("wrong", 0))
    skipped = int(body.get("skipped", 0))
    time_taken = int(body.get("time_taken", 0))
    challenger_id = int(body.get("challenger_id", 0) or 0)
    total = correct + wrong + skipped
    data = (await _db(_get_exam, cache_id))
    topic = data.get("topic", "ATLAS Exam") if data else "ATLAS Exam"
    page = data.get("page", 1) if data else 1
    try:
        save_result_to_db(user_id, cache_id, user_name, topic, page, total, correct, wrong, skipped, time_taken)
    except Exception as e:
        print(f"Save result warning: {e}")
    if challenger_id and user_id and challenger_id != user_id:
        asyncio.create_task(_send_web_challenge_comparison(
            user_id, challenger_id, cache_id, correct, wrong, total, time_taken))
    motivation, ayat = _pick_feedback(correct, total)
    return {"motivation": motivation, "ayat": ayat}

@app.post("/api/bookmark")
async def api_bookmark_add(request: Request):
    try:
        body = await request.json()
        user_id = int(body.get("user_id", 0) or 0)
        cache_id = body.get("cache_id", "")
        question_index = body.get("question_index", 0)
        question_data = body.get("question_data", {})
        topic = body.get("topic", "")
        page = body.get("page", 0)
        if not user_id:
            print(f"[bookmark] WARN: user_id=0, skipping save")
            return {"success": False, "message": "user_id missing"}
        ok, err = save_bookmark_to_db(user_id, cache_id, question_index, question_data, topic, page)
        print(f"[bookmark] save user={user_id} cache={cache_id[:8]} qi={question_index} ok={ok} err={err}")
        if not ok and err == "RLS_BLOCKED":
            return {"success": False, "message": "RLS blocked — Supabase SQL Editor এ গিয়ে রান করুন: ALTER TABLE bookmarks DISABLE ROW LEVEL SECURITY;"}
        return {"success": ok, "message": err if not ok else ""}
    except Exception as e:
        print(f"[bookmark] ERROR: {e}")
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)

@app.delete("/api/bookmark")
async def api_bookmark_del(request: Request):
    try:
        body = await request.json()
        user_id = int(body.get("user_id", 0) or 0)
        cache_id = body.get("cache_id", "")
        question_index = body.get("question_index", 0)
        ok = delete_bookmark_from_db(user_id, cache_id, question_index)
        return {"success": ok}
    except Exception as e:
        return JSONResponse({"success": False, "message": str(e)}, status_code=500)

@app.post("/api/new-exam")
async def api_new_exam(request: Request):
    return JSONResponse({"ok": False, "error": "generation_off", "message": AI_OFF_MSG})


@app.get("/api/leaderboard/{cache_id}")
async def api_leaderboard(cache_id: str):
    return {"disabled": True, "data": []}

@app.post("/api/solve-pdf")
async def api_solve_pdf(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "bad_json"}, status_code=400)
    cache_id = body.get("cache_id", "")
    answers = body.get("answers", {}) or {}
    data = (await _db(_get_exam, cache_id))
    if not data:
        return JSONResponse({"error": "not_found"}, status_code=404)
    if cache_id in exam_store:
        exam_store[cache_id]["last_answers"] = answers
    html = generate_solve_pdf_html(data, answers)
    try:
        pdf_bytes = await _render_pdf(html, data.get("mcqs"))
    except Exception as e:
        print(f"PDF render error: {e}")
        traceback.print_exc()
        await notify_owner(f"/api/solve-pdf failed for cache_id={cache_id}: {e}")
        return JSONResponse({"ok": False, "message": "PDF সুবিধা সাময়িকভাবে বন্ধ আছে।" if not PDF_RENDER_ENABLED else "PDF তৈরি ব্যর্থ হয়েছে।"}, status_code=500)
    b64 = base64.b64encode(pdf_bytes).decode("ascii")
    return {"ok": True, "pdf_b64": b64, "filename": f"ATLAS_Solve_{cache_id[:8]}.pdf"}

@app.post("/api/save-answers")
async def api_save_answers(request: Request):
    """Store answers server-side so /api/solve-pdf-direct can render instantly via a plain link."""
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False}, status_code=400)
    cache_id = body.get("cache_id", "")
    answers = body.get("answers", {}) or {}
    if cache_id in exam_store:
        exam_store[cache_id]["last_answers"] = answers
        asyncio.ensure_future(_precache_solve_pdf(cache_id))
        return {"ok": True}
    return JSONResponse({"ok": False})

async def _precache_solve_pdf(cache_id: str):
    """Pre-render Solve PDF in background so it's instant when user clicks."""
    try:
        data = (await _db(_get_exam, cache_id))
        if not data:
            return
        answers = data.get("last_answers", {}) or {}
        html = generate_solve_pdf_html(data, answers)
        if not PDF_RENDER_ENABLED:
            return
        pdf_bytes = await _render_pdf(html, data.get("mcqs"))
        if cache_id in exam_store:
            pass  # PDF bytes no longer cached in RAM
            print(f"[solve-pdf] pre-cached for {cache_id[:8]} ({len(pdf_bytes)} bytes)")
    except Exception as e:
        print(f"[solve-pdf] pre-cache error: {e}")
        await notify_owner(f"/api/save-answers precache failed for cache_id={cache_id}: {e}")

@app.get("/api/solve-pdf-html/{cache_id}")
async def api_solve_pdf_html(cache_id: str):
    """Browser-side Solve PDF: returns raw HTML instantly, no chromium/weasyprint needed.
    Client renders this via html2pdf.js in-browser."""
    try:
        data = (await _db(_get_exam, cache_id))
        if not data:
            return JSONResponse({"ok": False, "message": "Exam পাওয়া যায়নি।"}, status_code=404)
        raw_answers = data.get("last_answers", {}) or {}
        answers = {}
        try:
            for k, v in raw_answers.items():
                answers[str(k)] = v
        except Exception:
            answers = {}
        html = generate_solve_pdf_html(data, answers)
        return HTMLResponse(html)
    except Exception as e:
        print(f"solve-pdf-html error: {e}")
        traceback.print_exc()
        await notify_owner(f"/api/solve-pdf-html failed for cache_id={cache_id}: {e}")
        return JSONResponse({"ok": False, "message": "PDF তৈরি ব্যর্থ হয়েছে। আবার চেষ্টা করুন।"}, status_code=500)

@app.get("/api/solve-pdf-direct/{cache_id}")

async def api_solve_pdf_direct(cache_id: str):
    """Instant PDF link (like Premium PDF) — serves pre-cached PDF when available."""
    data = (await _db(_get_exam, cache_id))
    if not data:
        return JSONResponse({"ok": False, "message": "Exam পাওয়া যায়নি।"}, status_code=404)
    cached = data.get("cached_solve_pdf")
    if cached:
        print(f"[solve-pdf] serving cached for {cache_id[:8]}")
        return Response(
            content=cached,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="ATLAS_Solve_{cache_id[:8]}.pdf"'}
        )
    answers = data.get("last_answers", {}) or {}
    html = generate_solve_pdf_html(data, answers)
    try:
        pdf_bytes = await _render_pdf(html, data.get("mcqs"))
    except Exception as e:
        print(f"Solve PDF direct render error: {e}")
        traceback.print_exc()
        await notify_owner(f"/api/solve-pdf-direct failed for cache_id={cache_id}: {e}")
        return JSONResponse({"ok": False, "message": "PDF সুবিধা সাময়িকভাবে বন্ধ আছে।" if not PDF_RENDER_ENABLED else "PDF তৈরি ব্যর্থ হয়েছে।"}, status_code=500)
    if cache_id in exam_store:
        pass  # PDF bytes no longer cached in RAM
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="ATLAS_Solve_{cache_id[:8]}.pdf"'}
    )

# ============================================================
# SECTION 11.1: Back to Source API
# ============================================================
@app.post("/api/back-to-source")
async def api_back_to_source(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    cache_id = body.get("cache_id", "")
    user_id = int(body.get("user_id", 0) or 0)
    if not user_id:
        return JSONResponse({"ok": False, "message": "User ID প্রয়োজন।"})
    data = (await _db(_get_exam, cache_id))
    if not data:
        return JSONResponse({"ok": False, "message": "Source পাওয়া যায়নি।"})
    chat_id = data.get("chat_id") or user_id
    message_id = data.get("message_id")
    if not message_id:
        return JSONResponse({"ok": False, "message": "Pinned message reference নেই।"})
    text = "📌 Back to Source\n\n↑ উপরের message-এ tap করলেই আপনার মূল MCQ source-এ চলে যাবেন।"
    res = await _tg_send_message(chat_id, text, reply_to=message_id)
    if res and res.get("ok"):
        return {"ok": True, "message": "✅ Telegram-এ message পাঠানো হয়েছে।"}
    return JSONResponse({"ok": False, "message": "Telegram message পাঠানো যায়নি।"})

# ============================================================
# SECTION 11.2: Premium PDF API — POST
# ============================================================
@app.post("/api/premium-pdf")
async def api_premium_pdf_post(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    cache_id = body.get("cache_id", "")
    header_label = body.get("header_label", "")
    return await _do_premium_pdf(cache_id, header_label)

# ============================================================
# SECTION 11.3: Premium PDF API — GET (bot.py)
# ============================================================
@app.get("/api/premium-pdf-html/{cache_id}")
async def api_premium_pdf_html(cache_id: str):
    """Browser-side Premium PDF: returns raw HTML instantly (no chromium/
    weasyprint, works even with PDF_RENDER_ENABLED=0). Client renders this
    via html2pdf.js in-browser, same pattern as /api/solve-pdf-html."""
    try:
        data = (await _db(_get_exam, cache_id))
        if not data:
            return JSONResponse({"ok": False, "message": "Exam পাওয়া যায়নি।"}, status_code=404)
        mcqs = data.get("mcqs", [])
        if not mcqs:
            return JSONResponse({"ok": False, "message": "কোনো MCQ নেই।"}, status_code=404)
        html = generate_premium_pdf_html(mcqs, "ATLAS Practice Sheet")
        return HTMLResponse(html)
    except Exception as e:
        print(f"premium-pdf-html error: {e}")
        traceback.print_exc()
        return JSONResponse({"ok": False, "message": "PDF তৈরি ব্যর্থ হয়েছে। আবার চেষ্টা করুন।"}, status_code=500)

@app.get("/api/premium-pdf/{cache_id}")
async def api_premium_pdf_get(cache_id: str):
    try:
        data = (await _db(_get_exam, cache_id))
        if not data:
            print(f"[premium-pdf] exam not found: {cache_id}")
            return JSONResponse({"ok": False, "message": "Exam পাওয়া যায়নি।"}, status_code=404)
        mcqs = data.get("mcqs", [])
        if not mcqs:
            print(f"[premium-pdf] no mcqs for {cache_id}")
            return JSONResponse({"ok": False, "message": "কোনো MCQ নেই।"})
        header_label = "ATLAS Practice Sheet"
        html = generate_premium_pdf_html(mcqs, header_label)
        print(f"[premium-pdf] html built ({len(html)} chars), rendering PDF...")
        try:
            pdf_bytes = await _render_pdf(html, mcqs)
        except Exception as e:
            print(f"[premium-pdf] render error: {e}")
            traceback.print_exc()
            return JSONResponse({"ok": False, "message": f"PDF তৈরি ব্যর্থ হয়েছে: {str(e)[:120]}"}, status_code=500)
        print(f"[premium-pdf] success, pdf size={len(pdf_bytes)}")
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="ATLAS_Practice_Sheet_{cache_id[:8]}.pdf"'}
        )
    except Exception as e:
        print(f"[premium-pdf] UNHANDLED EXCEPTION: {type(e).__name__}: {e}")
        traceback.print_exc()
        return JSONResponse({"ok": False, "message": f"অপ্রত্যাশিত সমস্যা: {str(e)[:120]}"}, status_code=500)

async def _do_premium_pdf(cache_id: str, header_label: str = "") -> JSONResponse:
    data = (await _db(_get_exam, cache_id))
    if not data:
        return JSONResponse({"ok": False, "message": "Exam পাওয়া যায়নি।"}, status_code=404)
    mcqs = data.get("mcqs", [])
    if not mcqs:
        return JSONResponse({"ok": False, "message": "কোনো MCQ নেই।"})
    if not header_label:
        header_label = "ATLAS Practice Sheet"
    html = generate_premium_pdf_html(mcqs, header_label)
    try:
        pdf_bytes = await _render_pdf(html, mcqs)
    except Exception as e:
        print(f"Premium PDF render error: {e}")
        traceback.print_exc()
        return JSONResponse({"ok": False, "message": "PDF সুবিধা সাময়িকভাবে বন্ধ আছে।" if not PDF_RENDER_ENABLED else "PDF তৈরি ব্যর্থ হয়েছে।"}, status_code=500)
    b64 = base64.b64encode(pdf_bytes).decode("ascii")
    return JSONResponse({"ok": True, "pdf_b64": b64, "filename": f"ATLAS_Practice_Sheet_{cache_id[:8]}.pdf"})

# ============================================================
# SECTION 11.3B: Bookmark PDF API — POST (bot.py /bm command)
# ============================================================
@app.post("/api/bookmark-pdf")
async def api_bookmark_pdf(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    mcqs = body.get("mcqs", [])
    if not mcqs:
        return JSONResponse({"ok": False, "message": "কোনো Bookmark MCQ নেই।"}, status_code=400)
    header_label = body.get("header_label", "ATLAS Bookmark Practice Sheet")
    html = generate_premium_pdf_html(mcqs, header_label)
    try:
        pdf_bytes = await _render_pdf(html, mcqs)
    except Exception as e:
        print(f"Bookmark PDF render error: {e}")
        traceback.print_exc()
        await notify_owner(f"/api/bookmark-pdf failed: {e}")
        return JSONResponse({"ok": False, "message": f"PDF তৈরি ব্যর্থ হয়েছে: {str(e)[:120]}"}, status_code=500)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="ATLAS_Bookmark_Sheet.pdf"'}
    )

# ============================================================
# SECTION 11.4: CREATIVE PDF API (জ্ঞানমূলক / অনুধাবনমূলক)
# GET /api/creative-pdf/{cache_id}?ctype=knowledge|comprehension
# Returns raw PDF, or JSON {ok:false, reason:"..."} when data insufficient
# ============================================================
@app.get("/api/creative-pdf/{cache_id}")
async def api_creative_pdf(cache_id: str, ctype: str = "knowledge"):
    return JSONResponse({"ok": False, "error": "generation_off", "reason": AI_OFF_MSG})


# ============================================================
# SECTION 11.5: PDF RENDERER (Playwright / Chromium)
# ============================================================
_PDF_RENDER_SEMAPHORE = asyncio.Semaphore(1)  # v4.5: ~200MB/PDF render + bot/DB baseline on 512MB Render — only 1 render at a time is safe; others queue and run right after

async def notify_owner(text: str):
    """Best-effort Telegram alert to admin. Never raises."""
    if not BOT_TOKEN or not OWNER_ID:
        return
    if not PDF_RENDER_ENABLED and "PDF generation is currently disabled" in text:
        return  # expected while PDF render is off — don't spam owner
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={"chat_id": OWNER_ID, "text": f"🚨 ATLAS PDF ERROR\n\n{text[:3500]}"}
            )
    except Exception:
        pass


# Server-side PDF rendering (weasyprint/Chromium) is OFF by default — it
# spikes RAM past the 512MB limit. Set PDF_RENDER_ENABLED=1 to re-enable.
PDF_RENDER_ENABLED = os.getenv("PDF_RENDER_ENABLED", "0") == "1"


class PdfRenderDisabled(Exception):
    pass


async def _render_pdf(html: str, mcqs_ref: Optional[List[Dict]] = None) -> bytes:
    if not PDF_RENDER_ENABLED:
        raise PdfRenderDisabled("PDF generation is currently disabled")
    async with _PDF_RENDER_SEMAPHORE:
        return await _render_pdf_inner(html, mcqs_ref)


async def _render_pdf_inner(html: str, mcqs_ref: Optional[List[Dict]] = None) -> bytes:
    print(f"[PDF] _render_pdf called, html_len={len(html)}")
    # v4.5: WeasyPrint is now the PRIMARY renderer — pure HTML/CSS->PDF, no
    # browser process, ~50-100MB RAM vs Chromium's 300-500MB+, so it can't
    # OOM-crash the whole Render process. Falls back to Chromium/reportlab
    # only if WeasyPrint itself fails (e.g. unsupported CSS feature).
    try:
        pdf_bytes = await asyncio.wait_for(
            asyncio.to_thread(_render_pdf_weasyprint, html), timeout=30
        )
        print(f"[PDF] weasyprint rendered OK, size={len(pdf_bytes)} bytes")
        return pdf_bytes
    except Exception as e:
        print(f"[PDF] weasyprint FAILED ({type(e).__name__}: {e}) — falling back to Chromium")
        traceback.print_exc()
    return await _render_pdf_chromium(html, mcqs_ref)


def _render_pdf_weasyprint(html: str) -> bytes:
    from weasyprint import HTML
    buf = BytesIO()
    HTML(string=html).write_pdf(buf)
    return buf.getvalue()


async def _render_pdf_chromium(html: str, mcqs_ref: Optional[List[Dict]] = None) -> bytes:
    print(f"[PDF] _render_pdf called, html_len={len(html)}, CHROMIUM_PATH={CHROMIUM_PATH}")
    try:
        from playwright.async_api import async_playwright
        print("[PDF] playwright import OK")
        # v4.4: leaner memory footprint flags — Render free tier OOMs easily with
        # heavy Chromium, which crashes the WHOLE process (not just this request),
        # causing Render's edge to return a raw 502 HTML page for unrelated requests.
        flags = [
            "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage",
            "--single-process", "--headless=new",
            "--disable-extensions", "--disable-background-networking",
            "--disable-default-apps", "--disable-sync", "--disable-translate",
            "--metrics-recording-only", "--mute-audio", "--no-first-run",
            "--js-flags=--max-old-space-size=256",
        ]
        async with async_playwright() as p:
            print("[PDF] launching chromium...")
            browser = await asyncio.wait_for(
                p.chromium.launch(executable_path=CHROMIUM_PATH, args=flags), timeout=30
            )
            print("[PDF] chromium launched OK")
            try:
                page = await browser.new_page()
                print("[PDF] new_page OK, setting content...")
                # v4.4: hard timeout on the whole render pipeline — a hung page
                # (network wait, huge content) must never be allowed to hang the
                # process indefinitely and take the server down with it.
                await asyncio.wait_for(
                    page.set_content(html, wait_until="networkidle"), timeout=25
                )
                print("[PDF] set_content OK")
                await page.wait_for_timeout(600)
                pdf = await asyncio.wait_for(
                    page.pdf(
                        format="A4", print_background=True,
                        margin={"top": "0mm", "bottom": "0mm", "left": "0mm", "right": "0mm"}
                    ), timeout=30
                )
                print(f"[PDF] pdf rendered OK, size={len(pdf)} bytes")
                return pdf
            finally:
                await browser.close()
                print("[PDF] browser closed")
    except ImportError as ie:
        print(f"[PDF] playwright ImportError: {ie} — falling back to subprocess Chromium")
        return await _render_pdf_subprocess(html)
    except Exception as e:
        # v4.4: any playwright failure (timeout, crash, OOM signal) now also
        # falls back to the lighter subprocess renderer instead of raising
        # straight to a 500/crash — matches the ImportError fallback behavior.
        print(f"[PDF] playwright render FAILED ({type(e).__name__}: {e}) — falling back to subprocess Chromium")
        traceback.print_exc()
        try:
            return await _render_pdf_subprocess(html)
        except Exception as e2:
            print(f"[PDF] subprocess fallback ALSO FAILED: {e2}")
            traceback.print_exc()
            if not mcqs_ref:
                raise
            print("[PDF] falling back to reportlab (low-memory, no-Chromium) renderer")
            try:
                return _render_pdf_reportlab(mcqs_ref)
            except Exception as e3:
                print(f"[PDF] reportlab fallback ALSO FAILED: {e3}")
                traceback.print_exc()
                raise


def _render_pdf_reportlab(mcqs: List[Dict]) -> bytes:
    """v4.4: final fallback PDF engine — no Chromium/browser needed at all,
    so it can never OOM the process. Used only when Playwright AND subprocess
    Chromium both fail (e.g. Render free-tier out of memory)."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    import glob as _glob

    font_name = "Helvetica"
    for fp in _glob.glob("/usr/share/fonts/**/NotoSansBengali*.ttf", recursive=True) + \
              _glob.glob("/usr/share/fonts/**/NotoSans-Regular.ttf", recursive=True):
        try:
            pdfmetrics.registerFont(TTFont("ATLASFont", fp))
            font_name = "ATLASFont"
            break
        except Exception:
            continue

    buf = BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    width, height = A4
    margin = 15 * mm
    y = height - margin
    line_h = 6.5 * mm
    c.setFont(font_name, 11)
    c.drawString(margin, y, "ATLAS Practice Sheet")
    y -= line_h * 1.5

    def _wrap(text: str, max_chars: int = 85):
        text = text or ""
        out, cur = [], ""
        for word in text.split(" "):
            if len(cur) + len(word) + 1 > max_chars:
                out.append(cur)
                cur = word
            else:
                cur = (cur + " " + word).strip()
        if cur:
            out.append(cur)
        return out or [""]

    c.setFont(font_name, 9)
    for i, mcq in enumerate(mcqs, 1):
        q = mcq.get("question", "")
        opts = mcq.get("options", [])
        for line in _wrap(f"{i}. {q}"):
            if y < margin + line_h:
                c.showPage()
                c.setFont(font_name, 9)
                y = height - margin
            c.drawString(margin, y, line)
            y -= line_h
        labels = ["A", "B", "C", "D"]
        for j, opt in enumerate(opts[:4]):
            for line in _wrap(f"   {labels[j]}) {opt}", 80):
                if y < margin + line_h:
                    c.showPage()
                    c.setFont(font_name, 9)
                    y = height - margin
                c.drawString(margin, y, line)
                y -= line_h
        y -= line_h * 0.5
    c.showPage()
    c.save()
    return buf.getvalue()


async def _render_pdf_subprocess(html: str) -> bytes:
    import subprocess, tempfile, os as _os
    with tempfile.NamedTemporaryFile(suffix=".html", delete=False, mode='w', encoding='utf-8') as f:
        f.write(html)
        html_path = f.name
    pdf_path = html_path.replace(".html", ".pdf")
    try:
        print(f"[PDF] running subprocess chromium: {CHROMIUM_PATH}")
        subprocess.run([
            CHROMIUM_PATH, "--headless", "--no-sandbox",
            "--disable-gpu", "--disable-dev-shm-usage",
            f"--print-to-pdf={pdf_path}", html_path
        ], timeout=45, check=True)
        print("[PDF] subprocess chromium done")
        with open(pdf_path, 'rb') as f:
            return f.read()
    except Exception as se:
        print(f"[PDF] subprocess chromium FAILED: {se}")
        traceback.print_exc()
        raise
    finally:
        try: _os.unlink(html_path)
        except: pass
        try: _os.unlink(pdf_path)
        except: pass

# ============================================================
# SECTION 12: HTML GENERATORS
# ============================================================

def _esc(s) -> str:
    if s is None:
        s = ""
    elif not isinstance(s, str):
        s = str(s)
    out = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # Stored safe formatting (<b>Answer:</b>, sub/sup) real render hobe,
    # literal tag na — baki sob escaped-i thake.
    import re as _re
    out = _re.sub(r"&lt;(/?)(b|strong|i|em|u|sub|sup)&gt;", r"<\1\2>", out, flags=_re.I)
    out = _re.sub(r"&lt;br\s*/?&gt;", "<br>", out, flags=_re.I)
    return out

def _not_found_html() -> str:
    return """<!DOCTYPE html>
<html lang="bn"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<style>body{background:#0A0D1E;color:#E8EAFF;font-family:'Noto Sans Bengali',sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;text-align:center;margin:0;}h2{color:#F87171;}p{color:#7A82C8;}</style>
</head><body><div><h2>⚠️ এক্সাম পাওয়া যায়নি</h2><p>লিংকটি মেয়াদোত্তীর্ণ বা ভুল হতে পারে।</p></div></body></html>"""

def generate_solve_pdf_html(data: Dict, answers: Dict) -> str:
    """ATLAS Solve Sheet — same A4 2-column theme as Premium PDF, with explanations + correct/wrong marking."""
    mcqs = data["mcqs"]
    topic = data.get("topic", "ATLAS Exam")
    labels = ["a", "b", "c", "d"]

    def strip_prefix(opt, oi: int) -> str:
        clean = opt if isinstance(opt, str) else str(opt if opt is not None else "")
        if oi < 0 or oi >= len(labels):
            return clean
        for pfx in [f"{labels[oi].upper()}) ", f"{labels[oi].upper()})", f"({labels[oi]}) ",
                    f"({labels[oi]})", f"{labels[oi]}) ", f"{labels[oi]})"]:
            if clean.startswith(pfx):
                return clean[len(pfx):].strip()
        return clean

    # Build per-question render data (answered or not, all questions included)
    items = []
    for i, q in enumerate(mcqs):
        try:
            correct_idx = q.get("answer", 0)
            if isinstance(correct_idx, str):
                correct_idx = {'A': 0, 'B': 1, 'C': 2, 'D': 3}.get(correct_idx.upper(), 0)
            try:
                correct_idx = int(correct_idx)
            except (TypeError, ValueError):
                correct_idx = 0
            if correct_idx < 0 or correct_idx > 3:
                correct_idx = 0
            user_answer = answers.get(str(i))
            try:
                user_idx = int(user_answer) if (user_answer is not None and user_answer != -1) else -1
            except (TypeError, ValueError):
                user_idx = -1
            items.append({"q": q, "num": i + 1, "correct_idx": correct_idx, "user_idx": user_idx})
        except Exception as e:
            print(f"[solve-pdf] skipped malformed MCQ at index {i}: {e}")
            continue

    correct_ct = sum(1 for it in items if it["user_idx"] == it["correct_idx"])
    wrong_ct = sum(1 for it in items if it["user_idx"] != -1 and it["user_idx"] != it["correct_idx"])
    skipped_ct = sum(1 for it in items if it["user_idx"] == -1)
    neg_mark = round(wrong_ct * 0.25, 2)
    score = round(correct_ct - wrong_ct * 0.25, 2)

    summary_html = f'''
    <div class="score-card">
        <div class="score-left"><div class="score-title">📋 ATLAS Solve Sheet</div><div class="score-sub">{_esc(topic)}</div></div>
        <div class="score-right"><div class="score-big">{score}</div><div class="score-lbl">/ {len(items)} নম্বর</div></div>
    </div>
    <div class="summary-bar">
        <div class="sum-item"><div class="sum-val s-correct">✅ {correct_ct}</div><div class="sum-lbl">সঠিক</div></div>
        <div class="sum-item"><div class="sum-val s-wrong">❌ {wrong_ct}</div><div class="sum-lbl">ভুল</div></div>
        <div class="sum-item"><div class="sum-val s-skip">⏭️ {skipped_ct}</div><div class="sum-lbl">স্কিপ</div></div>
        <div class="sum-item"><div class="sum-val s-neg">-{neg_mark}</div><div class="sum-lbl">নেগেটিভ</div></div>
    </div>'''

    pages_html = ""
    PER_PAGE = 8  # explanations make cards taller than plain Premium PDF
    total_pages = max(1, (len(items) + PER_PAGE - 1) // PER_PAGE)

    for p_i, page_idx in enumerate(range(0, len(items), PER_PAGE)):
        chunk = items[page_idx:page_idx + PER_PAGE]
        n = len(chunk)
        if n <= 4:
            qfs, ofs, gap = 12.5, 12, "12px"
        elif n <= 6:
            qfs, ofs, gap = 11.5, 11, "10px"
        else:
            qfs, ofs, gap = 10.5, 10, "8px"

        half = (n + 1) // 2
        left_col = chunk[:half]
        right_col = chunk[half:]

        def render_q(it):
            q = it["q"]
            num = it["num"]
            correct_idx = it["correct_idx"]
            user_idx = it["user_idx"]
            q_text = _esc(q.get("question", ""))
            opts = (q.get("options") or [])[:4]
            opts_html = ""
            for oi, opt in enumerate(opts):
                clean = _esc(strip_prefix(opt, oi))
                cls = ""
                mark = ""
                if oi == correct_idx:
                    cls = "correct"
                    mark = " ✅"
                elif oi == user_idx and user_idx != correct_idx:
                    cls = "wrong"
                    mark = " ❌"
                opts_html += f'<div class="opt-line {cls}">({labels[oi]}) {clean}{mark}</div>'
            exp = q.get("explanation", "")
            exp_html = f'<div class="exp-box"><span class="exp-hd">📋 ব্যাখ্যা:</span> {_esc(exp)}</div>' if exp else ""
            return (f'<div class="q-block" style="margin-bottom:{gap};">'
                    f'<div class="q-text"><span class="q-num">{num}.</span> {q_text}</div>'
                    f'<div class="opts-grid">{opts_html}</div>{exp_html}</div>')

        def _safe_render(it):
            try:
                return render_q(it)
            except Exception as e:
                print(f"[solve-pdf] render skip q{it.get('num')}: {e}")
                return ""
        left_html = "".join(_safe_render(it) for it in left_col)
        right_html = "".join(_safe_render(it) for it in right_col)

        pb = 'page-break-after:always;' if (p_i + 1) < total_pages else ''
        page_header = summary_html if p_i == 0 else f'<div class="header-bar">📋 ATLAS Solve Sheet — {_esc(topic)}</div>'
        pages_html += f'''
        <div class="page" style="{pb}font-size:{qfs}px;">
            {page_header}
            <div class="columns">
                <div class="col">{left_html}</div>
                <div class="divider-v"></div>
                <div class="col">{right_html}</div>
            </div>
            <div class="footer">🌐 atlascourses.com · ▶ youtube.com/@atlasprep</div>
        </div>'''

    return f'''<!DOCTYPE html>
<html lang="bn"><head><meta charset="UTF-8">
<style>
@import url('https://fonts.googleapis.com/css2?family=Noto+Sans+Bengali:wght@400;600;700&family=Inter:wght@400;600;700&display=swap');
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{font-family:'Noto Sans Bengali','Inter',sans-serif;color:#111;background:#fff;line-height:1.5;}}
.page{{padding:10mm 9mm;min-height:297mm;display:flex;flex-direction:column;}}
.header-bar{{background:linear-gradient(135deg,#d4f1f9,#cfe9ff);border:1.5px solid #9cc8db;border-radius:8px;text-align:center;padding:9px 0;margin-bottom:16px;font-weight:700;font-size:15px;color:#0a3d5c;font-family:'Inter','Noto Sans Bengali',sans-serif;letter-spacing:.3px;}}
.score-card{{background:linear-gradient(135deg,#1A1D2E 0%,#2D3057 50%,#1A1D2E 100%);color:#fff;border-radius:10px;padding:14px 18px;margin-bottom:12px;display:flex;justify-content:space-between;align-items:center;}}
.score-title{{font-size:17px;font-weight:800;color:#5A9FE0;letter-spacing:.5px;}}
.score-sub{{font-size:10px;opacity:.75;margin-top:2px;}}
.score-right{{text-align:right;}}
.score-big{{font-size:26px;font-weight:800;color:#22D47A;}}
.score-lbl{{font-size:9px;opacity:.75;}}
.summary-bar{{display:flex;gap:8px;margin-bottom:14px;background:#f8f9ff;border-radius:8px;padding:9px 12px;border:1px solid #e0e4ff;}}
.sum-item{{flex:1;text-align:center;}}
.sum-val{{font-size:16px;font-weight:800;}}
.sum-lbl{{font-size:9px;color:#7A82A8;margin-top:1px;}}
.s-correct{{color:#22D47A;}}.s-wrong{{color:#F87171;}}.s-skip{{color:#FBBF24;}}.s-neg{{color:#F87171;}}
.columns{{display:flex;gap:0;flex:1;}}
.col{{flex:1;min-width:0;padding:0 10px;}}
.divider-v{{width:1.5px;background:linear-gradient(#bbb,#ddd,#bbb);margin:0 2px;}}
.q-block{{page-break-inside:avoid;}}
.q-text{{font-weight:600;line-height:1.5;margin-bottom:4px;color:#15233a;}}
.q-num{{font-weight:800;color:#0a3d5c;}}
.opts-grid{{padding-left:8px;}}
.opt-line{{font-size:0.92em;line-height:1.45;white-space:normal;color:#222;padding:1px 4px;border-radius:4px;}}
.opt-line.correct{{background:rgba(34,212,122,0.18);color:#0a6b3a;font-weight:700;}}
.opt-line.wrong{{background:rgba(248,113,113,0.18);color:#a3201a;font-weight:700;}}
.exp-box{{margin-top:3px;margin-left:8px;padding:4px 8px;background:#f0f4fb;border-left:2.5px solid #5A5FE0;border-radius:0 6px 6px 0;font-size:0.85em;color:#333;}}
.exp-hd{{color:#5A5FE0;font-weight:700;}}
.footer{{text-align:center;font-size:9.5px;color:#777;margin-top:10px;padding-top:5px;border-top:1px solid #ddd;}}
@page{{size:A4;margin:0;}}
</style></head><body>{pages_html}</body></html>'''

def generate_premium_pdf_html(mcqs: List[Dict], header_label: str = "ATLAS Practice Sheet") -> str:
    """ATLAS Premium PDF — same 2-column boxed-card style as QuizBot's /sheet command."""
    labels = ["A", "B", "C", "D"]
    PER_PAGE = 10
    total_pages = max(1, (len(mcqs) + PER_PAGE - 1) // PER_PAGE)
    pages_html = ""

    for p_i, page_idx in enumerate(range(0, len(mcqs), PER_PAGE)):
        chunk = mcqs[page_idx:page_idx + PER_PAGE]
        items = ""
        for i, q in enumerate(chunk):
            idx = q.get("answer", 0)
            if isinstance(idx, str):
                idx = {'A': 0, 'B': 1, 'C': 2, 'D': 3}.get(idx.upper(), 0)
            try:
                ci = int(idx)
            except (TypeError, ValueError):
                ci = 0
            if ci < 0 or ci > 3:
                ci = 0
            opts = (q.get("options") or [])[:4]
            ans_label = labels[ci] if ci < len(opts) else "A"
            exp = _esc(q.get("explanation", ""))

            opts_html = ""
            for j, opt in enumerate(opts):
                label = labels[j] if j < 4 else str(j + 1)
                cls = "opt correct" if j == ci else "opt"
                mark = " ✓" if j == ci else ""
                opts_html += f'<div class="{cls}">({label}) {_esc(opt)}{mark}</div>'

            items += f'''<div class="card">
  <div class="qno">{page_idx + i + 1:02d}.</div>
  <div class="qtxt">{_esc(q.get('question',''))}</div>
  <div class="opts-wrap">{opts_html}</div>
  <div class="ans-row"><span class="ans-badge">['{ans_label}']</span></div>
  {f'<div class="exp-box"><b>ব্যাখ্যা:</b> {exp}</div>' if exp else ''}
</div>'''

        pb = 'page-break-after:always;' if (p_i + 1) < total_pages else ''
        pages_html += f'<div class="page" style="{pb}"><div class="grid">{items}</div></div>'

    return f'''<!DOCTYPE html>
<html><head><meta charset="UTF-8">
<style>
@import url('https://fonts.googleapis.com/css2?family=Noto+Sans+Bengali:wght@400;600;700;800&display=swap');
@page{{size:A4;margin:8mm 10mm;}}
*{{margin:0;padding:0;box-sizing:border-box;}}
body{{font-family:'Noto Sans Bengali',sans-serif;background:#fff;font-size:11px;}}
.hdr{{text-align:center;padding:10px 14px;background:#1a237e;color:#fff;margin-bottom:12px;border-radius:8px;}}
.hdr h1{{font-size:16px;font-weight:800;}}
.hdr .sub{{font-size:11px;color:#c5cae9;margin-top:3px;}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:10px;}}
.card{{background:#fff;border:1.5px solid #c5cae9;border-radius:8px;padding:9px 10px;break-inside:avoid;page-break-inside:avoid;}}
.qno{{font-size:10px;font-weight:800;color:#1a237e;margin-bottom:3px;}}
.qtxt{{font-size:12px;font-weight:700;color:#111;margin-bottom:7px;line-height:1.6;}}
.opts-wrap{{display:flex;flex-direction:column;gap:3px;margin-bottom:7px;}}
.opt{{font-size:11px;color:#333;padding:2px 6px;border-radius:4px;border:1px solid #e0e0e0;line-height:1.5;}}
.opt.correct{{background:#e8f5e9;border-color:#43a047;color:#1b5e20;font-weight:700;}}
.ans-row{{margin-bottom:4px;}}
.ans-badge{{font-size:10px;font-weight:800;color:#1b5e20;background:#f1f8e9;border:1px solid #81c784;border-radius:4px;padding:1px 7px;}}
.exp-box{{font-size:10.5px;color:#1a237e;background:#e8eaf6;border-left:3px solid #3949ab;padding:5px 7px;border-radius:0 5px 5px 0;line-height:1.55;}}
.footer{{text-align:center;font-size:9px;color:#9e9e9e;margin-top:12px;}}
</style></head>
<body>
<div class="hdr">
  <h1>📋 {_esc(header_label)}</h1>
  <div class="sub">📝 {len(mcqs)} MCQ</div>
</div>
{pages_html}
<div class="footer">🚀 ATLAS Special MCQ System — atlascourses.com</div>
</body></html>'''


def generate_creative_pdf_html(items: List[Dict], header_label: str, ctype: str) -> str:
    """জ্ঞানমূলক / অনুধাবনমূলক — A4, 2-column, premium color, answer in shadow box."""
    # Color theme per type
    if ctype == "knowledge":
        accent, accent2, ans_bg, ans_border = "#1565c0", "#42a5f5", "#e8f3ff", "#90caf9"
    else:
        accent, accent2, ans_bg, ans_border = "#6a1b9a", "#ab47bc", "#f6ebfb", "#ce93d8"

    def render_item(it, num):
        q = _esc(it.get("question", ""))
        a = _esc(it.get("answer", "")).replace("\n", "<br>")
        return (f'<div class="qa-block">'
                f'<div class="qa-q"><span class="qa-num">{num}.</span> {q}</div>'
                f'<div class="qa-a"><span class="qa-a-lbl">উত্তর:</span> {a}</div>'
                f'</div>')

    n = len(items)
    half = (n + 1) // 2
    left = "".join(render_item(it, i + 1) for i, it in enumerate(items[:half]))
    right = "".join(render_item(it, half + i + 1) for i, it in enumerate(items[half:]))

    # Single flowing layout across pages using CSS columns (auto-balances + fills page)
    all_items = "".join(render_item(it, i + 1) for i, it in enumerate(items))

    return f'''<!DOCTYPE html>
<html lang="bn"><head><meta charset="UTF-8">
<style>
@import url('https://fonts.googleapis.com/css2?family=Noto+Sans+Bengali:wght@400;600;700;800&display=swap');
*{{margin:0;padding:0;box-sizing:border-box}}
html,body{{font-family:'Noto Sans Bengali',sans-serif;color:#1a1a1a;background:#fff;line-height:1.6;font-size:12.5px;}}
.header-bar{{background:linear-gradient(135deg,{accent},{accent2});color:#fff;text-align:center;padding:12px 0;font-weight:800;font-size:18px;letter-spacing:.4px;margin-bottom:14px;border-radius:0 0 10px 10px;box-shadow:0 3px 8px rgba(0,0,0,0.18);}}
.content{{column-count:2;column-gap:18px;column-rule:1.5px solid #ddd;padding:0 10mm;}}
.qa-block{{break-inside:avoid;margin-bottom:14px;}}
.qa-q{{font-weight:700;color:#10243a;margin-bottom:6px;line-height:1.55;}}
.qa-num{{font-weight:800;color:{accent};}}
.qa-a{{background:{ans_bg};border:1px solid {ans_border};border-left:4px solid {accent};border-radius:8px;padding:9px 11px;font-size:0.95em;color:#243; box-shadow:0 2px 5px rgba(0,0,0,0.08);line-height:1.6;}}
.qa-a-lbl{{color:{accent};font-weight:800;margin-right:3px;}}
.footer{{text-align:center;font-size:9.5px;color:#888;margin-top:10px;padding:8px 0 0;border-top:1px solid #e3e3e3;}}
@page{{size:A4;margin:8mm 0 10mm;}}
</style></head><body>
<div class="header-bar">{_esc(header_label)}</div>
<div class="content">{all_items}</div>
<div class="footer">🌐 atlascourses.com · ▶ youtube.com/@atlasprep · ATLAS Premium Sheet</div>
</body></html>'''


# ============================================================
# SECTION 12.1: EXAM HTML (preserved from v2.4 — unchanged behavior)
# ============================================================
def generate_exam_html(cache_id: str, data: Dict, uid: int = 0, name: str = "", challenger: int = 0) -> str:
    mcqs = data["mcqs"]
    total = len(mcqs)
    topic = data.get("topic", "ATLAS Exam")
    tag = data.get("tag", "")
    page = data.get("page", 1)
    image_file_id = data.get("image_file_id", "")
    is_new_gen = data.get("is_new_gen", False)
    chat_id = data.get("chat_id", "")
    message_id = data.get("message_id", "")
    prompt_type = data.get("prompt_type", "prompt_1")
    prompt_display = PROMPT_DISPLAY_NAMES.get(prompt_type, "📋 ATLAS Special MCQ")

    cfg = {
        "cacheId": cache_id, "userId": uid, "total": total, "topic": topic,
        "tag": tag, "page": page, "imageFileId": image_file_id, "isNewGen": is_new_gen,
        "mcqs": mcqs, "negPerWrong": NEGATIVE_MARK, "secPerQ": SEC_PER_QUESTION,
        "hasSource": bool(chat_id and message_id), "promptDisplay": prompt_display,
        "baseUrl": PUBLIC_BASE_URL,
        "challengerId": challenger,
        "websiteUrl": "https://atlascourses.com",
        "youtubeUrl": "https://www.youtube.com/@atlasprep",
        "whatsappUrl": "https://wa.me/8801999681290",
        "groupsUrl": "https://t.me/MediAtlas/4221",
    }
    cfg_json = json.dumps(cfg, ensure_ascii=True)
    user_name_safe = (name or "").replace("'", "\\'").replace('"', '\\"')
    return _EXAM_HTML_TEMPLATE.replace("__CFG_JSON__", cfg_json).replace("__USER_NAME_SAFE__", user_name_safe)

_EXAM_HTML_TEMPLATE = r'''<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>ATLAS Special Exam</title>
<link href="https://fonts.googleapis.com/css2?family=Noto+Sans+Bengali:wght@400;600;700;800&display=swap" rel="stylesheet">
<style>
:root{
    --bg:#0A0D1E;--card-bg:#12162E;--card-hover:#1A1E3A;
    --border:#2A2E4A;--divider:#1E2240;
    --accent:#5A5FE0;--accent-light:rgba(90,95,224,0.12);--accent-glow:rgba(90,95,224,0.4);
    --atlas-bg:#0D1033;--atlas-card:#151A3E;--atlas-border:#3A3F6E;
    --atlas-text:#A8AEFF;--atlas-glow:rgba(90,95,224,0.2);--atlas-glow-strong:rgba(90,95,224,0.6);
    --text:#E8EAFF;--text-secondary:#7A82C8;--text-tertiary:#4A5080;
    --success:#22D47A;--success-light:rgba(34,212,122,0.15);--success-glow:rgba(34,212,122,0.3);
    --error:#F87171;--error-light:rgba(248,113,113,0.15);--warning:#FBBF24;
    --option-bg:#1A1E3A;--option-border:#2A2E4A;
    --btn-bg:#1A1E3A;--overlay:rgba(0,0,0,0.82);
    --shadow-sm:0 1px 6px rgba(0,0,0,0.3);--shadow-md:0 4px 20px rgba(0,0,0,0.5);
    --radius:12px;--radius-sm:8px;--radius-full:999px;
}
body.light-theme{
    --bg:#F5F6FB;--card-bg:#FFFFFF;--card-hover:#EFF1FA;
    --border:#D8DCEF;--divider:#E5E8F5;
    --accent:#4A4FD0;--accent-light:rgba(74,79,208,0.10);--accent-glow:rgba(74,79,208,0.28);
    --atlas-bg:#FFFFFF;--atlas-card:#F0F1FB;--atlas-border:#C9CDEE;
    --atlas-text:#3A3FB5;--atlas-glow:rgba(74,79,208,0.12);--atlas-glow-strong:rgba(74,79,208,0.35);
    --text:#1A1D38;--text-secondary:#5A5F85;--text-tertiary:#9094B8;
    --success:#16A360;--success-light:rgba(22,163,96,0.12);--success-glow:rgba(22,163,96,0.25);
    --error:#DC2626;--error-light:rgba(220,38,38,0.10);--warning:#D97706;
    --option-bg:#F7F8FD;--option-border:#D8DCEF;
    --btn-bg:#F0F1FB;--overlay:rgba(0,0,0,0.55);
    --shadow-sm:0 1px 6px rgba(0,0,0,0.06);--shadow-md:0 4px 20px rgba(0,0,0,0.10);
}
.theme-toggle{position:absolute;right:14px;top:10px;width:34px;height:34px;border-radius:50%;background:var(--option-bg);border:1.5px solid var(--border);color:var(--text);font-size:16px;display:flex;align-items:center;justify-content:center;cursor:pointer;z-index:60;transition:.2s;}
.theme-toggle:active{transform:scale(0.9);}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:'Noto Sans Bengali','Inter',sans-serif;background:var(--bg);color:var(--text);min-height:100vh;-webkit-tap-highlight-color:transparent;-webkit-user-select:none;user-select:none;}
.mode{display:none;}.mode.active{display:block;animation:fadeIn .25s ease;}
@keyframes fadeIn{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:translateY(0)}}
.wrap{max-width:600px;margin:0 auto;padding:16px 14px 90px;}
.header{position:sticky;top:0;z-index:50;background:var(--atlas-bg);border-bottom:1px solid var(--atlas-border);padding:10px 16px;display:flex;align-items:center;gap:8px;min-height:52px;}
.brand{font-size:18px;font-weight:900;background:linear-gradient(135deg,#818CF8,#C4B5FD,#F472B6);-webkit-background-clip:text;-webkit-text-fill-color:transparent;flex-shrink:0;}
.header-sub{font-size:11px;color:var(--text-secondary);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.exam-hdr{display:none;position:sticky;top:52px;z-index:49;background:var(--atlas-bg);border-bottom:1px solid var(--atlas-border);padding:7px 14px 6px;gap:8px;flex-wrap:wrap;align-items:center;}
.exam-hdr.visible{display:flex;}
.hdr-timer{font-size:19px;font-weight:900;letter-spacing:1px;font-variant-numeric:tabular-nums;color:var(--success);}
.hdr-timer.warn{color:var(--warning);}.hdr-timer.danger{color:var(--error);animation:blink .5s infinite;}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.3}}
.hdr-meta{font-size:10.5px;color:var(--text-secondary);flex:1;text-align:center;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}
.hdr-prog{font-size:11px;color:var(--text-secondary);font-weight:700;}
.hdr-bar-wrap{width:100%;height:3px;background:rgba(255,255,255,0.08);border-radius:2px;overflow:hidden;}
.hdr-bar-fill{height:100%;background:linear-gradient(90deg,var(--success),var(--accent));transition:width .5s;}
.hero{text-align:center;padding:20px 14px 14px;}
.hero-img{display:none;}
.hero-src-img{width:100%;max-height:300px;object-fit:contain;background:var(--card-bg);border:1px solid var(--border);border-radius:var(--radius);margin-bottom:14px;display:block;}
.hero-title{font-size:18px;font-weight:800;color:var(--accent);margin-bottom:4px;}
.hero-prompt{font-size:13px;color:var(--text-secondary);margin-bottom:12px;font-weight:600;}
.hero-stats{display:flex;justify-content:center;gap:8px;flex-wrap:wrap;}
.stat-box{background:var(--card-bg);border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px 16px;text-align:center;min-width:76px;}
.stat-val{font-size:18px;font-weight:800;color:var(--accent);}.stat-lbl{font-size:10px;color:var(--text-secondary);margin-top:2px;}
.info-card{background:var(--card-bg);border:1px solid var(--border);border-radius:var(--radius);padding:14px;margin:12px 0;}
.info-row{display:flex;justify-content:space-between;padding:7px 0;border-bottom:1px solid var(--divider);font-size:13px;}
.info-row:last-child{border-bottom:none;}.info-lbl{color:var(--text-secondary);}.info-val{font-weight:600;}
.timer2-card{background:var(--card-bg);border:1.5px solid var(--border);border-radius:var(--radius);padding:16px;margin:12px 0;}
.timer2-title{font-size:13px;font-weight:700;color:var(--text);margin-bottom:12px;text-align:center;}
.timer2-opts{display:flex;gap:10px;}
.timer2-btn{flex:1;padding:11px 0;border-radius:var(--radius-sm);border:1.5px solid var(--border);background:var(--option-bg);color:var(--text-secondary);font-size:14px;font-weight:700;cursor:pointer;transition:all .2s;font-family:'Noto Sans Bengali','Inter',sans-serif;position:relative;overflow:hidden;}
.timer2-btn::after{content:'';position:absolute;inset:0;background:rgba(255,255,255,0.06);opacity:0;transition:.2s;}
.timer2-btn:active::after{opacity:1;}
.timer2-btn.selected-yes{background:linear-gradient(135deg,#7c3aed,#5A5FE0);border-color:#7c3aed;color:#fff;box-shadow:0 0 14px rgba(124,58,237,0.45);transform:scale(1.03);}
.timer2-btn.selected-no{background:linear-gradient(135deg,#22D47A,#16a34a);border-color:#22D47A;color:#fff;box-shadow:0 0 14px rgba(34,212,122,0.35);transform:scale(1.03);}
.timer2-note{font-size:11px;color:var(--error);margin-top:8px;text-align:center;display:none;}
.timer2-note.show{display:block;}
.btn-start{width:100%;padding:15px;background:linear-gradient(135deg,var(--accent),#7c3aed);color:#fff;border:none;border-radius:var(--radius-sm);font-size:15px;font-weight:700;cursor:pointer;margin-top:10px;font-family:'Noto Sans Bengali','Inter',sans-serif;position:relative;overflow:hidden;box-shadow:0 4px 20px var(--accent-glow);transition:transform .15s,box-shadow .15s;}
.btn-start:active{transform:scale(0.97);}
.btn-start::before{content:'';position:absolute;top:-50%;left:-60%;width:40%;height:200%;background:rgba(255,255,255,0.15);transform:skewX(-20deg);animation:shimmer 2.5s infinite;}
@keyframes shimmer{0%{left:-60%}100%{left:120%}}
.hall-area{padding:12px 14px 100px;max-width:600px;margin:0 auto;}
.mcq-card{background:var(--card-bg);border:1px solid var(--border);border-radius:var(--radius);padding:16px;margin-bottom:12px;box-shadow:var(--shadow-sm);transition:border-color .3s;}
.mcq-card.done{border-color:var(--atlas-border);opacity:.9;}
.mcq-card.current{border-color:var(--accent);box-shadow:0 0 12px var(--accent-glow);}
.q-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;}
.q-num{font-size:11px;color:var(--accent);font-weight:700;background:var(--accent-light);padding:3px 9px;border-radius:var(--radius-full);}
.bm-btn{background:none;border:1px solid var(--border);font-size:14px;cursor:pointer;padding:4px 7px;border-radius:6px;transition:.2s;color:var(--text-secondary);}
.bm-btn.active{color:var(--warning);border-color:var(--warning);}
.q-text{font-size:14px;font-weight:600;margin-bottom:10px;line-height:1.7;}
.opt{display:flex;align-items:center;gap:10px;padding:10px 12px;margin-bottom:6px;background:var(--option-bg);border:1.5px solid var(--option-border);border-radius:var(--radius-sm);cursor:pointer;transition:all .18s;font-size:13px;}
.opt>span:nth-child(2){flex:1;}
.opt-icon{flex-shrink:0;margin-left:auto;}
.opt:hover:not(.locked){border-color:var(--accent);background:rgba(90,95,224,0.1);}
.opt.locked{cursor:default;pointer-events:none;}
.opt.correct-r{background:var(--success-light)!important;border-color:var(--success)!important;}
.opt.wrong-r{background:var(--error-light)!important;border-color:var(--error)!important;}
.opt.dim{opacity:.32;}
.opt-radio{width:20px;height:20px;border-radius:50%;border:2px solid var(--text-tertiary);display:flex;align-items:center;justify-content:center;flex-shrink:0;font-size:11px;font-weight:700;transition:all .18s;}
.opt.correct-r .opt-radio{border-color:var(--success);background:var(--success);color:#fff;}
.opt.wrong-r .opt-radio{border-color:var(--error);background:var(--error);color:#fff;}
.submit-fixed{position:fixed;bottom:0;left:0;right:0;width:100%;background:linear-gradient(135deg,#22D47A,#16a34a);color:#fff;border:none;padding:16px;font-size:16px;font-weight:700;cursor:pointer;z-index:200;box-shadow:0 -4px 24px rgba(34,212,122,0.5);font-family:'Noto Sans Bengali','Inter',sans-serif;display:none;overflow:hidden;}
.submit-fixed::before{content:'';position:absolute;top:-50%;left:-60%;width:40%;height:200%;background:rgba(255,255,255,0.12);transform:skewX(-20deg);animation:shimmer 3s infinite;}
.submit-fixed:active{transform:scale(0.98);}
.confirm-overlay{position:fixed;inset:0;background:var(--overlay);z-index:300;display:none;align-items:center;justify-content:center;padding:20px;}
.confirm-overlay.open{display:flex;animation:fadeIn .2s ease;}
.confirm-popup{background:var(--card-bg);border:1.5px solid var(--accent);border-radius:var(--radius);padding:24px 20px;max-width:380px;width:100%;text-align:center;box-shadow:0 8px 40px rgba(0,0,0,0.7),0 0 30px var(--accent-glow);}
.confirm-icon{font-size:36px;margin-bottom:12px;}
.confirm-title{font-size:17px;font-weight:800;color:var(--text);margin-bottom:8px;}
.confirm-body{font-size:13px;color:var(--text-secondary);margin-bottom:20px;line-height:1.6;}
.confirm-btns{display:flex;gap:10px;}
.confirm-btn{flex:1;padding:12px;border-radius:var(--radius-sm);border:none;font-size:14px;font-weight:700;cursor:pointer;font-family:'Noto Sans Bengali','Inter',sans-serif;transition:all .18s;}
.confirm-btn.yes{background:linear-gradient(135deg,var(--success),#16a34a);color:#fff;box-shadow:0 0 14px rgba(34,212,122,0.35);}
.confirm-btn.no{background:var(--option-bg);color:var(--text-secondary);border:1.5px solid var(--border);}
.confirm-btn:active{transform:scale(0.96);}
.nav-fab{position:fixed;right:0;top:50%;transform:translateY(-50%);width:38px;height:38px;background:var(--accent);border:none;border-radius:10px 0 0 10px;color:#fff;font-size:15px;cursor:pointer;z-index:101;display:none;align-items:center;justify-content:center;box-shadow:0 4px 12px var(--accent-glow);}
.nav-overlay{position:fixed;inset:0;background:var(--overlay);z-index:200;display:none;align-items:flex-end;}
.nav-overlay.open{display:flex;}
.nav-popup{width:100%;max-width:520px;margin:0 auto;background:var(--card-bg);border-radius:var(--radius) var(--radius) 0 0;padding:16px;border:1px solid var(--border);max-height:80vh;overflow-y:auto;}
.nav-title{font-size:14px;font-weight:700;color:var(--accent);margin-bottom:12px;text-align:center;}
.nav-grid{display:grid;grid-template-columns:repeat(8,1fr);gap:5px;}
@media(max-width:480px){.nav-grid{grid-template-columns:repeat(6,1fr);}}
.nav-num{aspect-ratio:1;border-radius:6px;background:var(--option-bg);border:1px solid var(--border);color:var(--text-secondary);font-size:11px;font-weight:600;display:flex;align-items:center;justify-content:center;cursor:pointer;}
.nav-num.ok{background:var(--success);color:#fff;border-color:var(--success);}
.nav-num.bad{background:var(--error);color:#fff;border-color:var(--error);}
.nav-close{display:block;margin:12px auto 0;padding:8px 20px;background:var(--accent);color:#fff;border:none;border-radius:8px;font-size:12px;font-weight:600;cursor:pointer;}
.result-score-card{background:linear-gradient(140deg,var(--atlas-bg),var(--atlas-card));border:1.5px solid var(--atlas-border);border-radius:var(--radius);padding:24px 18px;text-align:center;margin-bottom:14px;box-shadow:var(--shadow-md),0 0 24px var(--atlas-glow);}
.result-name{font-size:15px;font-weight:800;color:#fff;margin-bottom:10px;}
.result-big{font-size:52px;font-weight:900;color:var(--atlas-text);text-shadow:0 0 20px var(--atlas-glow-strong);}
.result-denom{font-size:52px;font-weight:900;color:var(--atlas-text);opacity:.75;}
.result-total-lbl{font-size:12px;color:var(--atlas-text);opacity:.6;margin-top:4px;}
.timer2-result{background:rgba(248,113,113,0.12);border:1px solid var(--error);border-radius:var(--radius-sm);padding:10px 14px;margin-top:10px;font-size:13px;color:var(--error);font-weight:600;}
.result-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:10px;}
.result-stat{background:var(--card-bg);border:1px solid var(--border);border-radius:var(--radius-sm);padding:12px 8px;text-align:center;}
.r-val{font-size:20px;font-weight:800;}.r-lbl{font-size:10px;color:var(--text-secondary);margin-top:2px;}
.c-val{color:var(--success);}.w-val{color:var(--error);}.s-val{color:var(--warning);}
.info-row2{background:var(--card-bg);border:1px solid var(--border);border-radius:var(--radius-sm);padding:11px 14px;margin-bottom:8px;display:flex;justify-content:space-between;font-size:13px;}
.mot-box{background:var(--card-bg);border:1px solid var(--accent-light);border-radius:var(--radius-sm);padding:12px 14px;margin-bottom:14px;}
.mot-grade{font-size:13px;font-weight:700;color:var(--success);margin-bottom:12px;line-height:1.6;}
.mot-divider{height:1px;background:var(--divider);margin:10px 0;}
.ayat-text{font-size:11px;color:var(--text-secondary);line-height:1.6;}
.result-btns{display:flex;flex-direction:column;gap:8px;margin-bottom:14px;}
.result-btn{padding:12px;border-radius:var(--radius-sm);border:1px solid var(--border);background:var(--btn-bg);color:var(--text);font-size:13px;font-weight:700;cursor:pointer;transition:all .2s;font-family:'Noto Sans Bengali','Inter',sans-serif;width:100%;text-align:center;}
.result-btn:hover{border-color:var(--accent);color:var(--accent);}.result-btn:active{opacity:0.8;}
.result-btn.primary{background:var(--accent);color:#fff;border-color:var(--accent);}
.result-btn.danger{background:#c0392b;color:#fff;border-color:#c0392b;}
.result-btn.success{background:var(--success);color:#fff;border-color:var(--success);}
.result-btn.purple{background:#7c3aed;color:#fff;border-color:#7c3aed;}
.divider{height:1px;background:var(--divider);margin:14px 0;}
.section-title{font-size:13px;font-weight:700;color:var(--text-secondary);margin-bottom:10px;}
.filter-bar{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap;}
.filter-btn{padding:6px 14px;border-radius:20px;border:1px solid var(--border);background:var(--card-bg);color:var(--text-secondary);cursor:pointer;font-size:11px;font-weight:600;transition:.2s;}
.filter-btn.active{background:var(--accent);color:#fff;border-color:var(--accent);}
.q-result-badge{font-size:11px;font-weight:700;padding:3px 9px;border-radius:var(--radius-full);margin-bottom:7px;display:inline-block;}
.q-result-badge.correct{background:var(--success-light);color:var(--success);}
.q-result-badge.wrong{background:var(--error-light);color:var(--error);}
.q-result-badge.skip{background:rgba(251,191,36,0.15);color:var(--warning);}
.exp-box{background:var(--card-hover);border-left:3px solid var(--accent);padding:10px 12px;margin-top:8px;border-radius:0 6px 6px 0;font-size:12px;line-height:1.5;}
.exp-hd{color:var(--accent);font-weight:700;font-size:11px;margin-bottom:3px;}
.loading{text-align:center;padding:60px 20px;color:var(--text-secondary);}
.spin{font-size:40px;animation:spin 1s linear infinite;display:block;margin-bottom:14px;}
@keyframes spin{to{transform:rotate(360deg)}}
.toast{position:fixed;bottom:80px;left:50%;transform:translateX(-50%);background:var(--card-bg);border:1px solid var(--border);color:var(--text);padding:10px 18px;border-radius:var(--radius-full);font-size:13px;font-weight:600;z-index:400;opacity:0;transition:opacity .3s;white-space:nowrap;pointer-events:none;}
.toast.show{opacity:1;}
</style>
</head>
<body>
<header class="header">
    <div class="brand">ATLAS</div>
    <div class="header-sub" id="headerSub">Special Exam</div>
    <button class="theme-toggle" id="themeToggle" onclick="toggleTheme()">🌙</button>
</header>
<div class="exam-hdr" id="examHdr">
    <span class="hdr-timer" id="hdrTimer">00:00</span>
    <span class="hdr-meta" id="hdrMeta">—</span>
    <span class="hdr-prog" id="hdrProg">0/0 (0%)</span>
    <div class="hdr-bar-wrap"><div class="hdr-bar-fill" id="hdrBarFill" style="width:0%"></div></div>
</div>
<div class="mode active" id="modeLoading">
    <div class="loading"><span class="spin">⏳</span><div>লোড হচ্ছে...</div></div>
</div>
<div class="mode" id="modePreExam">
    <div class="wrap">
        <div class="hero">
            <img id="preSrcImg" class="hero-src-img" src="" alt="" style="display:none;">
            <div class="hero-title" id="preTitle">—</div>
            <div class="hero-prompt" id="prePrompt">—</div>
            <div class="hero-stats">
                <div class="stat-box"><div class="stat-val" id="preQCount">—</div><div class="stat-lbl">📋 প্রশ্ন</div></div>
                <div class="stat-box"><div class="stat-val" id="preTimerDisp">—</div><div class="stat-lbl">⏱️ মোট সময়</div></div>
                <div class="stat-box"><div class="stat-val" id="prePage">—</div><div class="stat-lbl">📄 পেজ</div></div>
            </div>
        </div>
        <div class="info-card">
            <div class="info-row"><span class="info-lbl">Topic</span><span class="info-val" id="preTopic">—</span></div>
            <div class="info-row"><span class="info-lbl">Type</span><span class="info-val" id="preType">ATLAS Special MCQ</span></div>
            <div class="info-row"><span class="info-lbl">Negative</span><span class="info-val">প্রতি ভুলে -0.50</span></div>
            <div class="info-row"><span class="info-lbl">Timer</span><span class="info-val" id="preTimerRule">—</span></div>
        </div>
        <div class="timer2-card">
            <div class="timer2-title">⏱️ আপনি কি সেকেন্ড টাইমার?</div>
            <div class="timer2-opts">
                <button class="timer2-btn" id="t2yes" onclick="selectTimer2(true)">✅ হ্যাঁ</button>
                <button class="timer2-btn selected-no" id="t2no" onclick="selectTimer2(false)">❌ না</button>
            </div>
            <div class="timer2-note" id="t2note">⚠️ সেকেন্ড টাইমার হলে result এ আরও ৩% মার্ক কাটা যাবে!</div>
        </div>
        <button class="btn-start" onclick="startHall()">▶️ এক্সাম শুরু করুন</button>
    </div>
</div>
<div class="mode" id="modeHall">
    <div class="hall-area" id="hallArea"></div>
    <button class="submit-fixed" id="submitBtn" onclick="openConfirm()">📤 Submit করুন</button>
    <button class="nav-fab" id="navFab" onclick="openNav()">📋</button>
</div>
<div class="mode" id="modeResult">
    <div class="wrap" id="resultWrap"></div>
</div>
<div class="confirm-overlay" id="confirmOverlay">
    <div class="confirm-popup">
        <div class="confirm-icon">📋</div>
        <div class="confirm-title">সাবমিট করবেন?</div>
        <div class="confirm-body" id="confirmBody">একবার সাবমিট করলে আর পরিবর্তন করা যাবে না।</div>
        <div class="confirm-btns">
            <button class="confirm-btn no" onclick="closeConfirm()">↩️ Back</button>
            <button class="confirm-btn yes" onclick="doConfirmSubmit()">✅ Confirm</button>
        </div>
    </div>
</div>
<div class="nav-overlay" id="navOverlay" onclick="closeNav()">
    <div class="nav-popup" onclick="event.stopPropagation()">
        <div class="nav-title">📋 প্রশ্ন অগ্রগতি</div>
        <div class="nav-grid" id="navGrid"></div>
        <div style="text-align:center;margin-top:8px;font-size:10px;color:var(--text-secondary)" id="navStats"></div>
        <button class="nav-close" onclick="closeNav()">✕ বন্ধ</button>
    </div>
</div>
<div class="toast" id="toast"></div>
<script>
const CFG = __CFG_JSON__;
const LABELS = ['A','B','C','D'];
let questions = [], origQs = [];
let userAnswers = {}, bookmarks = {};
let submitted = false;
let totalSec = 30, totalLeft = 30, totalTimer = null;
let isSecondTimer = false;
let USER_NAME = '__USER_NAME_SAFE__';
const USER_ID = (CFG && CFG.userId !== undefined && CFG.userId !== null) ? Number(CFG.userId) : 0;

function init() {
    try {
        if (!CFG || !Array.isArray(CFG.mcqs) || CFG.mcqs.length === 0) {
            document.getElementById('modeLoading').innerHTML =
                '<div class="loading"><div style="font-size:40px;margin-bottom:14px">⚠️</div>' +
                '<div>এক্সাম পাওয়া যায়নি বা ফাঁকা।</div>' +
                '<div style="margin-top:10px;font-size:11px">পেজ refresh করুন বা bot-এ ফিরে যান।</div></div>';
            return;
        }
        questions = [...CFG.mcqs];
        origQs = [...CFG.mcqs];
        totalSec = Math.max(30, Math.ceil(CFG.total * CFG.secPerQ));
        totalLeft = totalSec;
        if (!USER_NAME) {
            try { const s = localStorage.getItem('atlas_name'); if (s) USER_NAME = s; } catch(e){}
        }
        document.getElementById('headerSub').textContent = CFG.topic || 'Special Exam';
        document.getElementById('preTitle').textContent = '📝 ' + (CFG.topic || 'ATLAS Special Exam');
        document.getElementById('prePrompt').textContent = CFG.promptDisplay || '';
        document.getElementById('preQCount').textContent = CFG.total;
        document.getElementById('preTopic').textContent = CFG.topic || '—';
        document.getElementById('preType').textContent = CFG.promptDisplay || 'ATLAS Special MCQ';
        document.getElementById('prePage').textContent = 'Page No: ' + (CFG.page || 1);
        document.getElementById('preTimerDisp').textContent = zp(Math.floor(totalSec/60)) + ':' + zp(totalSec%60);
        document.getElementById('preTimerRule').textContent = 'মোট ' + Math.ceil(CFG.total/2) + ' মিনিট • শেষ হলে auto submit';
        if (CFG.imageFileId) {
            const preImg = document.getElementById('preSrcImg');
            if (preImg) {
                preImg.src = CFG.baseUrl + '/api/tg-image/' + encodeURIComponent(CFG.imageFileId);
                preImg.style.display = 'block';
                preImg.onerror = () => { preImg.style.display = 'none'; };
            }
        }
        setMode('PreExam');
    } catch(err) {
        document.getElementById('modeLoading').innerHTML =
            '<div class="loading"><div style="font-size:40px;margin-bottom:14px">⚠️</div>' +
            '<div>লোড করতে সমস্যা হয়েছে।</div>' +
            '<div style="margin-top:10px;font-size:10px;color:#7A82C8">' + (err.message||'Unknown') + '</div></div>';
    }
}

function selectTimer2(val) {
    isSecondTimer = val;
    const yBtn = document.getElementById('t2yes');
    const nBtn = document.getElementById('t2no');
    const note = document.getElementById('t2note');
    if (val) {
        yBtn.className = 'timer2-btn selected-yes';
        nBtn.className = 'timer2-btn';
        note.className = 'timer2-note show';
    } else {
        yBtn.className = 'timer2-btn';
        nBtn.className = 'timer2-btn selected-no';
        note.className = 'timer2-note';
    }
}

function startHall() {
    if (!USER_NAME) USER_NAME = 'Student';
    userAnswers = {}; bookmarks = {}; submitted = false; totalLeft = totalSec;
    let html = '';
    questions.forEach((q, qi) => {
        const tagPrefix = '[ATLAS]\n' + (q._tag && q._tag!=='ATLAS' ? '['+q._tag+']\n' : '');
        html += '<div class="mcq-card'+(qi===0?' current':'')+'" id="qCard'+qi+'">'
            + '<div class="q-head"><span class="q-num">প্রশ্ন '+(qi+1)+'/'+questions.length+'</span>'
            + '<button class="bm-btn" id="bmBtn'+qi+'" onclick="toggleBm('+qi+')">🔖</button></div>'
            + '<div class="q-text">'+(tagPrefix+q.question).replace(/\n/g,'<br>')+'</div>';
        q.options.forEach((opt, oi) => {
            html += '<div class="opt" id="opt'+qi+'_'+oi+'" onclick="pickOpt('+qi+','+oi+')">'
                + '<span class="opt-radio">'+LABELS[oi]+'</span><span style="flex:1">'+opt+'</span></div>';
        });
        html += '</div>';
    });
    document.getElementById('hallArea').innerHTML = html;
    document.getElementById('submitBtn').style.display = 'block';
    document.getElementById('navFab').style.display = 'flex';
    document.getElementById('examHdr').classList.add('visible');
    document.getElementById('hdrMeta').textContent = (CFG.topic||'') + ' • Page ' + (CFG.page||1);
    setMode('Hall');
    window.scrollTo({top:0,behavior:'instant'});
    updateHdrTimer(); clearInterval(totalTimer);
    totalTimer = setInterval(() => {
        totalLeft--; updateHdrTimer();
        if (totalLeft <= 0) { stopAll(); doSubmit(); }
    }, 1000);
    updateHdrProg();
}

function updateHdrTimer() {
    const el = document.getElementById('hdrTimer'); if (!el) return;
    const t = Math.max(0, totalLeft);
    el.textContent = zp(Math.floor(t/60)) + ':' + zp(t%60);
    el.className = 'hdr-timer' + (t<=15?' danger':t<=60?' warn':'');
}

function updateHdrProg() {
    const answered = Object.keys(userAnswers).length;
    const total = questions.length;
    const pct = total ? Math.round(answered/total*100) : 0;
    document.getElementById('hdrProg').textContent = answered+'/'+total+' ('+pct+'%)';
    document.getElementById('hdrBarFill').style.width = pct+'%';
}

function pickOpt(qi, oi) {
    if (submitted || userAnswers[qi] !== undefined) return;
    userAnswers[qi] = oi;
    lockQuestion(qi, oi);
    updateHdrProg();
    setTimeout(() => {
        const nextIdx = findNextUnanswered(qi);
        if (nextIdx !== -1) {
            const nextCard = document.getElementById('qCard' + nextIdx);
            if (nextCard) {
                document.querySelectorAll('.mcq-card.current').forEach(c => c.classList.remove('current'));
                nextCard.classList.add('current');
                nextCard.scrollIntoView({behavior:'smooth', block:'center'});
            }
        }
    }, 100);
}

function findNextUnanswered(fromIdx) {
    for (let i = fromIdx + 1; i < questions.length; i++) {
        if (userAnswers[i] === undefined) return i;
    }
    return -1;
}

function lockQuestion(qi, chosen) {
    const card = document.getElementById('qCard'+qi); if (card) card.classList.add('done');
    questions[qi].options.forEach((_, oi) => {
        const el = document.getElementById('opt'+qi+'_'+oi); if (!el) return;
        el.classList.add('locked');
        if (oi === chosen) {
            el.style.borderColor = 'var(--accent)';
            el.style.background = 'rgba(90,95,224,0.18)';
            if (!el.querySelector('.opt-icon'))
                el.insertAdjacentHTML('beforeend','<span class="opt-icon" style="margin-left:auto;flex-shrink:0;">🔒</span>');
        } else el.classList.add('dim');
    });
}

function toggleBm(qi) {
    if(!USER_ID){showToast('⚠️ বুকমার্ক সেভ করতে Bot থেকে Web Exam খুলুন');return;}
    bookmarks[qi] = !bookmarks[qi];
    const btn = document.getElementById('bmBtn'+qi);
    if (btn) btn.className = 'bm-btn'+(bookmarks[qi]?' active':'');
    const btnR = document.getElementById('bmBtnR'+qi);
    if (btnR) btnR.className = 'bm-btn'+(bookmarks[qi]?' active':'');
    showToast(bookmarks[qi]?'🔖 বুকমার্ক করা হয়েছে':'🔖 বুকমার্ক রিমুভ');
    fetch('/api/bookmark',{
        method: bookmarks[qi]?'POST':'DELETE',
        headers:{'Content-Type':'application/json'},
        body: JSON.stringify({user_id:USER_ID,cache_id:CFG.cacheId,question_index:qi,question_data:questions[qi],topic:CFG.topic||'',page:CFG.page||0})
    }).then(function(r){return r.json();}).then(function(d){
        if(!d.success){showToast('⚠️ '+(d.message||'বুকমার্ক সেভ ব্যর্থ'));bookmarks[qi]=!bookmarks[qi];
            if(btn)btn.className='bm-btn'+(bookmarks[qi]?' active':'');
            if(btnR)btnR.className='bm-btn'+(bookmarks[qi]?' active':'');
        }
    }).catch(function(){showToast('⚠️ নেটওয়ার্ক ত্রুটি — আবার চেষ্টা করুন');});
}

function openNav() {
    let html='';
    questions.forEach((q,i)=>{
        let cls='nav-num';
        if (userAnswers[i]!==undefined){
            const ci = typeof q.answer==='string'?({'A':0,'B':1,'C':2,'D':3}[q.answer.toUpperCase()]||0):(q.answer||0);
            cls += userAnswers[i]===ci?' ok':' bad';
        }
        html+='<div class="'+cls+'" onclick="goToQ('+i+')">'+(i+1)+'</div>';
    });
    document.getElementById('navGrid').innerHTML=html;
    const ans=Object.keys(userAnswers).length;
    document.getElementById('navStats').textContent='✅ '+ans+' উত্তর | ⬜ '+(questions.length-ans)+' বাকি';
    document.getElementById('navOverlay').classList.add('open');
}
function closeNav(){ document.getElementById('navOverlay').classList.remove('open'); }
function goToQ(qi){
    closeNav();
    const el=document.getElementById('qCard'+qi);
    if(el) el.scrollIntoView({behavior:'smooth',block:'center'});
}

function openConfirm() {
    if (submitted) return;
    const un = questions.filter((_,i)=>userAnswers[i]===undefined).length;
    document.getElementById('confirmBody').textContent =
        un > 0
        ? un+'টি প্রশ্নের উত্তর দেওয়া হয়নি। একবার submit করলে আর পরিবর্তন করা যাবে না।'
        : 'সব প্রশ্নের উত্তর দিয়েছেন। একবার submit করলে আর পরিবর্তন করা যাবে না।';
    document.getElementById('confirmOverlay').classList.add('open');
}
function closeConfirm(){ document.getElementById('confirmOverlay').classList.remove('open'); }

function doConfirmSubmit() {
    closeConfirm();
    stopAll(); doSubmit();
}

function stopAll() { clearInterval(totalTimer); }

function doSubmit() {
    if (submitted) return;
    submitted = true; stopAll();
    document.getElementById('submitBtn').style.display='none';
    document.getElementById('navFab').style.display='none';
    document.getElementById('examHdr').classList.remove('visible');
    const timeTaken = Math.max(0, totalSec - totalLeft);
    let correct=0, wrong=0, skipped=0;
    questions.forEach((q,i)=>{
        const ci = typeof q.answer==='string'?({'A':0,'B':1,'C':2,'D':3}[q.answer.toUpperCase()]||0):(q.answer||0);
        const ua = userAnswers[i];
        if(ua===undefined) skipped++;
        else if(ua===ci) correct++;
        else wrong++;
    });
    const neg = parseFloat((wrong*CFG.negPerWrong).toFixed(2));
    let fin = parseFloat((correct-neg).toFixed(2));
    const pct = questions.length ? Math.round(correct/questions.length*100) : 0;
    const mins = Math.floor(timeTaken/60), secs = timeTaken%60;
    let timer2Deduction = 0;
    let finAfterTimer2 = fin;
    let timer2Neg = 0;
    let timer2Main = correct;
    if (isSecondTimer) {
        timer2Neg = parseFloat((wrong*0.25).toFixed(2));
        timer2Main = parseFloat((correct - timer2Neg).toFixed(2));
        timer2Deduction = parseFloat((questions.length * 0.03).toFixed(2));
        finAfterTimer2 = parseFloat((timer2Main - timer2Deduction).toFixed(2));
    }
    _saveAnswerSnapshot();
    fetch('/api/save-answers',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cache_id:CFG.cacheId,answers:lastAnswers})}).catch(()=>{});
    renderResult(correct,wrong,skipped,timeTaken,fin,neg,pct,mins,secs,'','',timer2Deduction,finAfterTimer2);
    fetch('/api/exam/result',{
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({cache_id:CFG.cacheId,user_id:USER_ID,user_name:USER_NAME,correct,wrong,skipped,time_taken:timeTaken,challenger_id:CFG.challengerId||0})
    }).then(r=>r.json()).then(d=>{
        const motBox = document.getElementById('motBox');
        if (motBox && (d.motivation || d.ayat)) {
            let mh = '<div class="mot-grade">'+(d.motivation||'')+'</div><div class="mot-divider"></div>';
            if (d.ayat) mh += '<div class="ayat-text">📖 '+d.ayat+'</div>';
            motBox.innerHTML = mh;
            motBox.style.display = 'block';
        }
    }).catch(()=>{});
}

function renderResult(correct,wrong,skipped,timeTaken,fin,neg,pct,mins,secs,motivation,ayat,timer2Ded,finFinal) {
    let html='';
    html+='<div class="result-score-card">';
    html+='<div class="result-name">📝 '+CFG.topic+'</div>';
    html+='<div><span class="result-big">'+finFinal.toFixed(2)+'</span><span class="result-denom">/'+questions.length+'</span></div>';
    html+='<div class="result-total-lbl">Final Score ('+pct+'%)</div>';
    if (isSecondTimer) {
        html+='<div class="timer2-result">⏱️ আপনি সেকেন্ড টাইমার হওয়ায় ৩% মার্ক কেটে:<br>Final Result: '+finFinal.toFixed(2)+'/'+questions.length+'</div>';
    }
    html+='</div>';
    html+='<div class="result-grid">';
    html+='<div class="result-stat"><div class="r-val c-val">✅ '+correct+'</div><div class="r-lbl">সঠিক</div></div>';
    html+='<div class="result-stat"><div class="r-val w-val">❌ '+wrong+'</div><div class="r-lbl">ভুল</div></div>';
    html+='<div class="result-stat"><div class="r-val s-val">⏭️ '+skipped+'</div><div class="r-lbl">স্কিপ</div></div>';
    html+='</div>';
    if (isSecondTimer) {
        const t2neg = parseFloat((wrong*0.25).toFixed(2));
        html+='<div class="info-row2"><span>📊 Negative</span><span style="color:var(--error)">-'+t2neg.toFixed(2)+' ('+wrong+'×0.25)</span></div>';
        html+='<div class="info-row2"><span>⏱️ 2nd Timer (-3% of '+questions.length+')</span><span style="color:var(--error)">-'+timer2Ded.toFixed(2)+'</span></div>';
    } else {
        html+='<div class="info-row2"><span>📊 Negative</span><span style="color:var(--error)">-'+neg.toFixed(2)+' ('+wrong+'×'+CFG.negPerWrong+')</span></div>';
    }
    html+='<div class="info-row2"><span>🏆 Final Score</span><span style="color:var(--accent);font-weight:700">'+finFinal.toFixed(2)+'/'+questions.length+' ('+pct+'%)</span></div>';
    html+='<div class="info-row2" style="margin-bottom:14px"><span>⏱️ সময়</span><span>'+mins+'m '+secs+'s</span></div>';
    if(motivation||ayat){
        html+='<div class="mot-box" id="motBox"><div class="mot-grade">'+motivation+'</div><div class="mot-divider"></div>';
        if(ayat) html+='<div class="ayat-text">📖 '+ayat+'</div>';
        html+='</div>';
    } else {
        html+='<div class="mot-box" id="motBox" style="display:none"></div>';
    }
    html+='<div class="result-btns">';
    html+='<button class="result-btn primary" onclick="practiceAgain()">🔄 Practice Again</button>';
    html+='<button class="result-btn success" onclick="solvePDF()">📄 Solve PDF</button>';
    html+='<button class="result-btn primary" id="newExamBtn" onclick="startNewExam()">🆕 New Exam</button>';
    if(CFG.hasSource) html+='<button class="result-btn" id="backSrcBtn" onclick="backToSource()">↩️ Back to Source</button>';
    html+='<button class="result-btn danger" onclick="mistakePractice()">❌ Mistake Practice (Only Wrong) - ('+wrong+'/'+questions.length+')</button>';
    html+='<button class="result-btn purple" onclick="specialPractice()">🔥 Special Practice (Wrong+Skip) - ('+(wrong+skipped)+'/'+questions.length+')</button>';
    html+='<button class="result-btn" onclick="openLink(CFG.websiteUrl)">🌐 ATLAS Website</button>';
    html+='<button class="result-btn" onclick="openLink(CFG.youtubeUrl)">▶️ YouTube Channel</button>';
    html+='<button class="result-btn" onclick="openLink(CFG.whatsappUrl)">💬 WhatsApp</button>';
    html+='<button class="result-btn" onclick="openLink(CFG.groupsUrl)">📢 Groups+Channels</button>';
    html+='</div>';
    html+='<div class="divider"></div>';
    html+='<div class="section-title">📋 Solve Sheet</div>';
    html+='<div class="filter-bar">';
    html+='<button class="filter-btn active" onclick="filt(event,\'all\')">সব</button>';
    html+='<button class="filter-btn" onclick="filt(event,\'correct\')">✅ সঠিক</button>';
    html+='<button class="filter-btn" onclick="filt(event,\'wrong\')">❌ ভুল</button>';
    html+='<button class="filter-btn" onclick="filt(event,\'skip\')">⏭️ স্কিপ</button>';
    html+='</div><div id="solveSheet">'+buildSolve('all')+'</div>';
    document.getElementById('resultWrap').innerHTML=html;
    setMode('Result');
    // instant jump to top of result page (no smooth delay)
    window.scrollTo(0, 0);
    requestAnimationFrame(()=>{ window.scrollTo(0, 0); });
}

function buildSolve(filter) {
    let html='';
    questions.forEach((q,i)=>{
        const ci=typeof q.answer==='string'?({'A':0,'B':1,'C':2,'D':3}[q.answer.toUpperCase()]||0):(q.answer||0);
        const ua=userAnswers[i];
        const st=ua===undefined?'skip':ua===ci?'correct':'wrong';
        if(filter!=='all'&&st!==filter) return;
        const stL=st==='correct'?'✅ সঠিক':st==='wrong'?'❌ ভুল':'⏭️ স্কিপ';
        const bmActive = bookmarks[i] ? ' active' : '';
        html+='<div class="mcq-card" data-status="'+st+'">';
        html+='<div class="q-head"><span class="q-result-badge '+st+'">'+stL+'</span>'
            + '<button class="bm-btn'+bmActive+'" id="bmBtnR'+i+'" onclick="toggleBm('+i+')">🔖</button></div>';
        html+='<div class="q-head"><span class="q-num">প্রশ্ন '+(i+1)+'/'+questions.length+'</span></div>';
        const tagPrefix = '[ATLAS]\n' + (q._tag && q._tag!=='ATLAS' ? '['+q._tag+']\n' : '');
        html+='<div class="q-text">'+(tagPrefix+q.question).replace(/\n/g,'<br>')+'</div>';
        q.options.forEach((opt,oi)=>{
            let cls='opt locked',icon='';
            if(oi===ci){cls+=' correct-r';icon='<span class="opt-icon">✅</span>';}
            else if(oi===ua&&ua!==ci){cls+=' wrong-r';icon='<span class="opt-icon">❌</span>';}
            else cls+=' dim';
            html+='<div class="'+cls+'"><span class="opt-radio">'+LABELS[oi]+'</span><span>'+opt+'</span>'+icon+'</div>';
        });
        if(q.explanation) {
            const expSuffix = q._exp ? ('\n\n📌 '+q._exp) : '';
            html+='<div class="exp-box"><div class="exp-hd">📋 ব্যাখ্যা</div>'+(q.explanation+expSuffix).replace(/\n/g,'<br>')+'</div>';
        }
        html+='</div>';
    });
    return html||'<div style="color:var(--text-secondary);text-align:center;padding:20px">কোনো প্রশ্ন নেই</div>';
}

function filt(e,t){
    document.querySelectorAll('.filter-btn').forEach(b=>b.classList.remove('active'));
    e.target.classList.add('active');
    document.getElementById('solveSheet').innerHTML=buildSolve(t);
}

let lastAnswers={};
function _saveAnswerSnapshot(){
    lastAnswers={};
    for(var k in userAnswers){ if(userAnswers.hasOwnProperty(k)) lastAnswers[Number(k)]=userAnswers[k]; }
}

function _getCorrectIdx(q){
    if(typeof q.answer==='string') return {'A':0,'B':1,'C':2,'D':3}[q.answer.toUpperCase()]||0;
    return (typeof q.answer==='number')?q.answer:0;
}

function practiceAgain(){
    questions=[...origQs];
    totalSec=Math.max(30,Math.ceil(questions.length*CFG.secPerQ));
    userAnswers={};bookmarks={};submitted=false;
    startHall();
}

function mistakePractice(){
    const wrongQs=origQs.filter(function(q,i){
        var ci=_getCorrectIdx(q);
        var ua=lastAnswers[i];
        return ua!==undefined&&ua!==null&&ua!==ci;
    });
    if(!wrongQs.length){showToast('🎉 কোনো ভুল নেই!');return;}
    _startPractice(wrongQs);
}

function specialPractice(){
    const filtered=origQs.filter(function(q,i){
        var ci=_getCorrectIdx(q);
        var ua=lastAnswers[i];
        return ua===undefined||ua===null||ua!==ci;
    });
    if(!filtered.length){showToast('✅ সব সঠিক ছিল!');return;}
    _startPractice(filtered);
}

function _startPractice(filtered){
    questions=filtered;
    origQs=[...filtered];
    totalSec=Math.max(30,Math.ceil(questions.length*CFG.secPerQ));
    userAnswers={};bookmarks={};submitted=false;
    lastAnswers={};
    startHall();
}

function startNewExam(){
    var ov=document.getElementById('newExamOverlay');
    if(!ov){
        var d=document.createElement('div');
        d.id='newExamOverlay';
        d.style.cssText='position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(10,10,30,0.95);z-index:9999;display:flex;align-items:center;justify-content:center;';
        d.innerHTML='<div style="text-align:center;max-width:360px;padding:30px;background:var(--card-bg,#1a1a3e);border-radius:20px;border:1px solid var(--accent,#5a5fe0)">'
            +'<div style="font-size:40px;margin-bottom:12px">🧠</div>'
            +'<div style="font-size:18px;font-weight:700;color:var(--accent,#5a5fe0);margin-bottom:8px">নতুন MCQ তৈরি হচ্ছে...</div>'
            +'<div id="neProgressLabel" style="font-size:13px;color:var(--text-secondary,#aaa);margin-bottom:14px">AI থেকে প্রশ্ন জেনারেট করা হচ্ছে</div>'
            +'<div style="background:rgba(90,95,224,0.15);border-radius:10px;height:18px;overflow:hidden;margin-bottom:8px">'
            +'<div id="neBarFill" style="height:100%;width:0%;background:linear-gradient(90deg,#5a5fe0,#7b61ff);border-radius:10px;transition:width 0.5s"></div></div>'
            +'<div id="neTimerLabel" style="font-size:12px;color:var(--text-secondary,#aaa);margin-bottom:16px">⏱️ 0 সেকেন্ড</div>'
            +'<button id="neStartBtn" disabled onclick="neGoToExam()" style="width:100%;padding:14px;border:none;border-radius:12px;font-size:16px;font-weight:700;cursor:pointer;'
            +'background:rgba(90,95,224,0.3);color:rgba(255,255,255,0.4);pointer-events:none">🚀 Start Exam</button>'
            +'</div>';
        document.body.appendChild(d);
        ov=d;
    }
    ov.style.display='flex';
    var elapsed=0, neReady=false, neUrl='';
    var neTimer=setInterval(function(){
        elapsed++;
        var el=document.getElementById('neTimerLabel');
        if(el) el.textContent='⏱️ '+elapsed+' সেকেন্ড';
        var bar=document.getElementById('neBarFill');
        if(bar&&!neReady){
            var pct=Math.min(90,Math.round((elapsed/60)*90));
            bar.style.width=pct+'%';
        }
        var lbl=document.getElementById('neProgressLabel');
        if(lbl&&!neReady){
            var msgs=['AI থেকে প্রশ্ন জেনারেট করা হচ্ছে','MCQ ফরম্যাট চেক হচ্ছে','অপশন ভেরিফাই হচ্ছে','প্রায় শেষ হয়ে আসছে'];
            lbl.textContent=msgs[Math.min(Math.floor(elapsed/8),msgs.length-1)];
        }
    },1000);
    var ctrl=new AbortController();
    var tid=setTimeout(function(){ctrl.abort();},120000);
    fetch('/api/new-exam',{
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({cache_id:CFG.cacheId,user_id:USER_ID}),
        signal:ctrl.signal
    }).then(function(r){
        if(!r.ok) throw new Error('HTTP '+r.status);
        return r.json();
    }).then(function(d){
        clearTimeout(tid);
        if(d.ok&&d.new_cache_id){
            neReady=true;
            neUrl='/exam/'+d.new_cache_id+'?uid='+USER_ID+'&name='+encodeURIComponent(USER_NAME);
            var bar=document.getElementById('neBarFill');
            if(bar) bar.style.width='100%';
            var lbl=document.getElementById('neProgressLabel');
            if(lbl){lbl.textContent='✅ '+(d.count||'')+ ' টি MCQ তৈরি হয়েছে!';lbl.style.color='#4ade80';}
            var btn=document.getElementById('neStartBtn');
            if(btn){btn.disabled=false;btn.style.background='linear-gradient(135deg,#22c55e,#16a34a)';btn.style.color='#fff';btn.style.pointerEvents='auto';btn.style.boxShadow='0 0 20px rgba(34,197,94,0.4)';}
            clearInterval(neTimer);
            window._neUrl=neUrl;
        } else {
            clearInterval(neTimer);
            showToast(d.message||'❌ তৈরি করা যায়নি।',4000);
            ov.style.display='none';
        }
    }).catch(function(e){
        clearTimeout(tid);clearInterval(neTimer);
        var msg=e.name==='AbortError'?'⏱️ Timeout — আবার চেষ্টা করো':'❌ Network error';
        showToast(msg,4000);
        ov.style.display='none';
    });
}
function neGoToExam(){
    if(window._neUrl) window.location.href=window._neUrl;
}

function backToSource(){
    const btn=document.getElementById('backSrcBtn');
    if(btn){btn.disabled=true;btn.textContent='⏳ পাঠানো হচ্ছে...';}
    fetch('/api/back-to-source',{
        method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({cache_id:CFG.cacheId,user_id:USER_ID})
    }).then(r=>r.json()).then(d=>{
        if(d.ok){
            showToast('✅ Telegram-এ পাঠানো হয়েছে। Bot-এ গিয়ে message-এ tap করুন।');
            if(btn){btn.textContent='✅ Telegram-এ চেক করুন';setTimeout(()=>{btn.disabled=false;btn.textContent='↩️ Back to Source';},4000);}
        }else{
            showToast(d.message||'❌ Error');
            if(btn){btn.disabled=false;btn.textContent='↩️ Back to Source';}
        }
    }).catch(()=>{
        showToast('❌ Network error');
        if(btn){btn.disabled=false;btn.textContent='↩️ Back to Source';}
    });
}

function solvePDF(){
    var btn=document.querySelector('.result-btn.success');
    if(btn){btn.disabled=true;btn.textContent='⏳ PDF তৈরি হচ্ছে...';}
    fetch('/api/solve-pdf-direct/'+CFG.cacheId).then(function(r){
        if(!r.ok) return r.json().then(function(j){throw new Error(j.message||('HTTP '+r.status));}).catch(function(){throw new Error('HTTP '+r.status);});
        return r.blob();
    }).then(function(blob){
        var url=URL.createObjectURL(blob);
        window.open(url,'_blank');
        if(btn){btn.disabled=false;btn.textContent='📄 Solve PDF';}
    }).catch(function(e){
        showToast('❌ PDF তৈরি ব্যর্থ: '+(e&&e.message?e.message:'Unknown error'));
        if(btn){btn.disabled=false;btn.textContent='📄 Solve PDF';}
    });
}

function openLink(url){ if(url) window.open(url,'_blank'); }
function zp(n){return String(n).padStart(2,'0');}
function setMode(m){
    document.querySelectorAll('.mode').forEach(el=>el.classList.remove('active'));
    document.getElementById('mode'+m).classList.add('active');
}
function showToast(msg,dur){
    dur=dur||2800;
    const t=document.getElementById('toast');
    t.textContent=msg;t.classList.add('show');
    clearTimeout(t._t);t._t=setTimeout(()=>t.classList.remove('show'),dur);
}
function toggleTheme() {
    const isLight = document.body.classList.toggle('light-theme');
    document.getElementById('themeToggle').textContent = isLight ? '☀️' : '🌙';
    try { localStorage.setItem('atlas_theme', isLight ? 'light' : 'dark'); } catch(e){}
}
function applyStoredTheme() {
    let saved = 'dark';
    try { saved = localStorage.getItem('atlas_theme') || 'dark'; } catch(e){}
    if (saved === 'light') {
        document.body.classList.add('light-theme');
        const t = document.getElementById('themeToggle');
        if (t) t.textContent = '☀️';
    }
}
applyStoredTheme();
init();
</script>
</body>
</html>'''

# ============================================================
# SECTION 13: STARTUP
# ============================================================
def _ensure_supabase_bookmarks_table():
    try:
        client = get_supabase()
        client.table('bookmarks').select('id').limit(1).execute()
        print("[startup] bookmarks table OK (SELECT works)")
    except Exception as e:
        err = str(e)
        print(f"[startup] bookmarks table check failed: {err}")
        print("[startup] ⚠️ If bookmarks don't save, run in Supabase SQL Editor:")
        print("""  CREATE TABLE IF NOT EXISTS bookmarks (
    id BIGSERIAL PRIMARY KEY, user_id BIGINT, cache_id TEXT,
    question_index INTEGER, question_data TEXT, topic TEXT, page INTEGER, created_at TEXT
  );
  CREATE INDEX IF NOT EXISTS idx_bookmarks_user ON bookmarks(user_id);
  ALTER TABLE bookmarks DISABLE ROW LEVEL SECURITY;""")
    try:
        test_row = {
            'user_id': -1, 'cache_id': '_rls_test_', 'question_index': -1,
            'question_data': '{}', 'topic': '', 'page': 0,
            'created_at': int(datetime.now(BD_TZ).timestamp())
        }
        client = get_supabase()
        client.table('bookmarks').insert(test_row).execute()
        client.table('bookmarks').delete().eq('user_id', -1).eq('cache_id', '_rls_test_').execute()
        print("[startup] bookmarks INSERT/DELETE OK (RLS not blocking)")
    except Exception as e:
        err = str(e)
        print(f"[startup] ⚠️ bookmarks WRITE BLOCKED: {err}")
        if "row-level security" in err.lower() or "rls" in err.lower() or "policy" in err.lower() or "42501" in err:
            print("[startup] 🔴 RLS is ENABLED on bookmarks table! Bookmarks will NOT save!")
            print("[startup] 🔴 FIX: Run in Supabase SQL Editor: ALTER TABLE bookmarks DISABLE ROW LEVEL SECURITY;")
        else:
            print("[startup] 🔴 Bookmark writes failing for unknown reason — check Supabase permissions")

@app.on_event("startup")
async def startup():
    print("=" * 60)
    print("🌐 ATLAS Exam Server v3.0 Starting...")
    print("=" * 60)
    get_supabase_backup()
    _ensure_supabase_bookmarks_table()
    print("✅ Exam Server Ready!")
    print("=" * 60)

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "7860"))
    uvicorn.run(app, host="0.0.0.0", port=port)