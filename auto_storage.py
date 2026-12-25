"""
auto_storage.py — /auto (Chorcha scraping) persistent storage for AtlasBot.

Same tables/semantics as QuizBot core.py:
  chorcha_token   (id=1, token)          owner /chorchatoken, env fallback
  auto_link_map   (context||label -> url) লেখা=link saves
  auto_click_cache(from_url|||label -> target_url) permanent click cache

Primary store: Cloudflare D1 via storage.d1_query (existing AtlasBot
storage layer). Fallback: local JSON file data/auto_store.json so the
system still works if D1 env is not configured (survives within one
deploy; D1 is the durable store). Token value is never logged.
"""
import os
import re
import json
import time
import asyncio
import logging

logger = logging.getLogger(__name__)

_LOCAL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "auto_store.json")
_lock = asyncio.Lock()
_ensured = set()

_TABLES = {
    "chorcha_token": "CREATE TABLE IF NOT EXISTS chorcha_token (id INTEGER PRIMARY KEY CHECK (id = 1), token TEXT NOT NULL, updated_at INTEGER)",
    "auto_link_map": "CREATE TABLE IF NOT EXISTS auto_link_map (cache_key TEXT PRIMARY KEY, label TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', url TEXT NOT NULL, updated_at INTEGER)",
    "auto_click_cache": "CREATE TABLE IF NOT EXISTS auto_click_cache (cache_key TEXT PRIMARY KEY, target_url TEXT NOT NULL, updated_at INTEGER)",
}


def _d1():
    try:
        from storage import d1_query, d1_enabled
        return d1_query if d1_enabled() else None
    except Exception:
        return None


async def _ensure(table: str) -> bool:
    q = _d1()
    if not q:
        return False
    if table in _ensured:
        return True
    res = await q(_TABLES[table])
    if res.get("ok"):
        _ensured.add(table)
        return True
    return False


def _local_load() -> dict:
    try:
        with open(_LOCAL_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _local_save(data: dict):
    try:
        os.makedirs(os.path.dirname(_LOCAL_PATH), exist_ok=True)
        tmp = _LOCAL_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _LOCAL_PATH)
    except Exception as e:
        logger.warning(f"[auto_storage] local save failed: {type(e).__name__}")


# ---------------- chorcha token ----------------

async def chorcha_token_set(token: str):
    token = (token or "").strip()
    if not token:
        raise ValueError("empty token")
    async with _lock:
        if await _ensure("chorcha_token"):
            res = await _d1()(
                "INSERT INTO chorcha_token (id, token, updated_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET token=excluded.token, updated_at=excluded.updated_at",
                [token, int(time.time())],
            )
            if res.get("ok"):
                return
        data = _local_load()
        data["chorcha_token"] = token
        _local_save(data)


async def chorcha_token_get() -> str:
    try:
        if await _ensure("chorcha_token"):
            res = await _d1()("SELECT token FROM chorcha_token WHERE id = 1")
            rows = res.get("results") or []
            if rows and rows[0].get("token"):
                return rows[0]["token"]
    except Exception:
        pass
    return (_local_load().get("chorcha_token") or "").strip()


# ---------------- link map (লেখা=link) ----------------

async def auto_link_map_set(label: str, url: str, context: str = ""):
    cache_key = f"{context}||{label}"
    async with _lock:
        if await _ensure("auto_link_map"):
            res = await _d1()(
                "INSERT INTO auto_link_map (cache_key, label, context, url, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET url=excluded.url, updated_at=excluded.updated_at",
                [cache_key, label, context, url, int(time.time())],
            )
            if res.get("ok"):
                return
        data = _local_load()
        data.setdefault("link_map", {})[cache_key] = {"label": label, "context": context, "url": url}
        _local_save(data)


async def auto_link_map_get(label: str, context: str = ""):
    rows = []
    try:
        if await _ensure("auto_link_map"):
            res = await _d1()("SELECT label, context, url FROM auto_link_map")
            rows = res.get("results") or []
    except Exception:
        rows = []
    if not rows:
        rows = list((_local_load().get("link_map") or {}).values())
    # exact context+label, then global, then whitespace-squashed fuzzy
    for r in rows:
        if context and r.get("context") == context and r.get("label") == label:
            return r.get("url")
    for r in rows:
        if not r.get("context") and r.get("label") == label:
            return r.get("url")
    squash = lambda s: re.sub(r"\s+", "", s or "")
    wanted = squash(label)
    if not wanted:
        return None
    any_match = None
    for r in rows:
        if squash(r.get("label")) == wanted:
            if context and r.get("context") == context:
                return r.get("url")
            any_match = any_match or r.get("url")
    return any_match


# ---------------- click cache ----------------

async def auto_click_cache_set(from_url: str, label: str, target_url: str):
    cache_key = f"{from_url}|||{label}"
    async with _lock:
        if await _ensure("auto_click_cache"):
            res = await _d1()(
                "INSERT INTO auto_click_cache (cache_key, target_url, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(cache_key) DO UPDATE SET target_url=excluded.target_url, updated_at=excluded.updated_at",
                [cache_key, target_url, int(time.time())],
            )
            if res.get("ok"):
                return
        data = _local_load()
        data.setdefault("click_cache", {})[cache_key] = target_url
        _local_save(data)


async def auto_click_cache_get(from_url: str, label: str):
    cache_key = f"{from_url}|||{label}"
    try:
        if await _ensure("auto_click_cache"):
            res = await _d1()("SELECT target_url FROM auto_click_cache WHERE cache_key = ?", [cache_key])
            rows = res.get("results") or []
            if rows:
                return rows[0].get("target_url")
    except Exception:
        pass
    return (_local_load().get("click_cache") or {}).get(cache_key)
