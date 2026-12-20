"""In-memory pending-queue state so the 5s pickup poll never hits the DB.

The bot process is the only writer of new queue rows (student button click),
so it can track pending ids itself:
- enqueue (bot.py)        -> note_enqueued(qid)
- claim/done observed by the per-request progress task (bot.py, status
  leaves 'pending')       -> note_left_pending(qid)
- /api/queue/pending (exam_server.py) serves len(pending_ids) from memory.
  It touches the DB only to initialize after startup and to resync at most
  once per RESYNC_INTERVAL seconds (covers rows enqueued while the bot was
  restarting, or inserted outside the bot). Muse-side claim stays an
  atomic DB update; this state is only a wake-up signal, never the truth.
"""
import threading
import time

RESYNC_INTERVAL = 600  # seconds; at most one DB resync per 10 minutes

_lock = threading.Lock()
_pending_ids = set()
# Long-poll wake signal (2026-12-19): set iff _pending_ids is non-empty.
# claim-download with wait_ms blocks on this (in a worker thread) instead
# of the hook polling every 5s — enqueue signals it, claim wakes <100ms
# later, empty wait costs zero DB queries and zero tokens.
_pending_event = threading.Event()


def _sync_event_locked() -> None:
    if _pending_ids:
        _pending_event.set()
    else:
        _pending_event.clear()


# Enqueue generation: lets a long-poll waiting on reserved (other
# agent's turn) rows wake instantly when a NEW row enqueues, instead
# of busy-looping DB claim retries.
_gen = 0
_gen_cond = threading.Condition()


def enqueue_gen() -> int:
    with _gen_cond:
        return _gen


def wait_gen_change(gen: int, timeout: float) -> bool:
    with _gen_cond:
        return _gen_cond.wait_for(lambda: _gen != gen, max(0.0, timeout))


def wait_pending(timeout: float) -> bool:
    """Block until a pending row exists or timeout; True if pending."""
    if pending_count() > 0:
        return True
    _pending_event.wait(max(0.0, timeout))
    return pending_count() > 0
_initialized = False
_last_resync = 0.0
# ids added/removed while a resync DB query is in flight, so the resync
# result does not clobber fresher in-memory events.
_added_during_resync = set()
_removed_during_resync = set()
_resync_in_flight = False


def note_enqueued(qid: int) -> None:
    with _lock:
        _pending_ids.add(int(qid))
        _sync_event_locked()
        if _resync_in_flight:
            _added_during_resync.add(int(qid))
    global _gen
    with _gen_cond:
        _gen += 1
        _gen_cond.notify_all()


def note_left_pending(qid: int) -> None:
    with _lock:
        _pending_ids.discard(int(qid))
        _sync_event_locked()
        if _resync_in_flight:
            _removed_during_resync.add(int(qid))


def pending_count() -> int:
    with _lock:
        return len(_pending_ids)


def needs_resync(force: bool = False) -> bool:
    with _lock:
        if _resync_in_flight:
            return False
        if force:
            return True
        return (not _initialized) or (time.monotonic() - _last_resync >= RESYNC_INTERVAL)


def begin_resync() -> bool:
    """Claim the resync slot; False if another resync is already running."""
    global _resync_in_flight
    with _lock:
        if _resync_in_flight:
            return False
        _resync_in_flight = True
        _added_during_resync.clear()
        _removed_during_resync.clear()
        return True


def finish_resync(db_pending_ids) -> int:
    """Install DB truth, preserving events that happened during the query."""
    global _initialized, _last_resync, _resync_in_flight
    with _lock:
        ids = {int(i) for i in db_pending_ids}
        ids |= _added_during_resync
        ids -= _removed_during_resync
        _pending_ids.clear()
        _pending_ids.update(ids)
        _sync_event_locked()
        _initialized = True
        _last_resync = time.monotonic()
        _resync_in_flight = False
        return len(_pending_ids)


def abort_resync() -> None:
    global _resync_in_flight, _last_resync
    with _lock:
        _resync_in_flight = False
        # Back off a minute on failure instead of retrying every poll.
        _last_resync = time.monotonic() - RESYNC_INTERVAL + 60


# ── Image prefetch (2026-12-18 speed): on image RECEIVE (before the type
# button click) the bot already downloaded the bytes for the type-selection
# photo. Keep them + a pre-warmed MCQ-cache lookup keyed by file_unique_id
# so the click path and claim-download skip Telegram download + cache DB
# query. Same process serves bot + exam_server, so this dict is shared.
# Bounded: max 8 entries, 30 min TTL, image bytes capped per entry.
_PREFETCH_MAX = 8
_PREFETCH_TTL = 1800
_PREFETCH_MAX_BYTES = 2_500_000
_prefetch = {}  # unique_id -> {ts, image: bytes|None, cache: dict|None}


def _prefetch_prune(now: float) -> None:
    for uid in [u for u, e in _prefetch.items()
                if now - e['ts'] > _PREFETCH_TTL]:
        del _prefetch[uid]
    while len(_prefetch) > _PREFETCH_MAX:
        del _prefetch[min(_prefetch, key=lambda u: _prefetch[u]['ts'])]


def note_prefetch_image(unique_id, image_bytes) -> None:
    if not unique_id or not image_bytes:
        return
    if len(image_bytes) > _PREFETCH_MAX_BYTES:
        return
    now = time.monotonic()
    with _lock:
        entry = _prefetch.get(unique_id) or {'cache': None}
        entry.update(ts=now, image=bytes(image_bytes))
        _prefetch[unique_id] = entry
        _prefetch_prune(now)


def note_prefetch_cache(unique_id, cache_by_type) -> None:
    """cache_by_type: {prompt_type: mcqs} pre-warmed lookup ({} = miss)."""
    if not unique_id or cache_by_type is None:
        return
    now = time.monotonic()
    with _lock:
        entry = _prefetch.get(unique_id) or {'image': None}
        entry.update(ts=now, cache=dict(cache_by_type))
        _prefetch[unique_id] = entry
        _prefetch_prune(now)


def get_prefetch_image(unique_id):
    if not unique_id:
        return None
    with _lock:
        entry = _prefetch.get(unique_id)
        if not entry or time.monotonic() - entry['ts'] > _PREFETCH_TTL:
            return None
        return entry.get('image')


def get_prefetch_cache(unique_id):
    """(warmed, cache_by_type): warmed=False means no pre-warm happened,
    caller must do the DB lookup itself."""
    if not unique_id:
        return False, {}
    with _lock:
        entry = _prefetch.get(unique_id)
        if not entry or entry.get('cache') is None:
            return False, {}
        if time.monotonic() - entry['ts'] > _PREFETCH_TTL:
            return False, {}
        return True, dict(entry['cache'])


# ── Progress-task registry (2026-12-18 speed): deliver calls
# /api/queue/progress-stop, which cancels the per-request progress task
# and awaits it, so the final caption edit needs no 2.5s race-guard
# sleep and progress edits need no per-tick DB status query. Same
# process/event loop serves bot + exam_server, so tasks live here.
import asyncio as _asyncio

_progress_tasks = {}   # qid -> asyncio.Task (the _queue_progress_task)
_progress_stopped = set()


def register_progress(qid: int, task) -> None:
    with _lock:
        _progress_tasks[int(qid)] = task
        _progress_stopped.discard(int(qid))


def unregister_progress(qid: int) -> None:
    with _lock:
        _progress_tasks.pop(int(qid), None)
        _progress_stopped.discard(int(qid))


def mark_progress_stopped(qid: int) -> None:
    with _lock:
        _progress_stopped.add(int(qid))


def progress_stopped(qid: int) -> bool:
    with _lock:
        return int(qid) in _progress_stopped


async def stop_progress(qid: int) -> bool:
    """Mark stopped + cancel + await the progress task. True if a task
    was registered (its in-flight edit, if any, has settled client-side
    before this returns, so the final caption edit cannot be overwritten
    by a later progress tick)."""
    qid = int(qid)
    mark_progress_stopped(qid)
    with _lock:
        task = _progress_tasks.get(qid)
    if task is None or task.done():
        return False
    task.cancel()
    try:
        await _asyncio.wait_for(
            _asyncio.gather(task, return_exceptions=True), timeout=3)
    except Exception:
        pass
    return True


# ── Usage stash (2026-12-18 speed): bot increments usage in background
# right after enqueue; stash the post-increment caption numbers here so
# claim-download can include them in the row and deliver needs no SQL
# query for them. Bounded + TTL; a miss just falls back to deliver's
# old query, so correctness never depends on this.
_USAGE_TTL = 3600
_USAGE_MAX = 64
_usage_stash = {}  # qid -> (ts, {usage_count, daily_limit, practice_count})


def note_usage(qid: int, usage: dict) -> None:
    if not usage:
        return
    now = time.monotonic()
    with _lock:
        _usage_stash[int(qid)] = (now, dict(usage))
        for k in [k for k, (ts, _) in _usage_stash.items()
                  if now - ts > _USAGE_TTL]:
            del _usage_stash[k]
        while len(_usage_stash) > _USAGE_MAX:
            del _usage_stash[min(_usage_stash,
                                 key=lambda k: _usage_stash[k][0])]


def get_usage(qid: int):
    with _lock:
        entry = _usage_stash.get(int(qid))
        if not entry or time.monotonic() - entry[0] > _USAGE_TTL:
            return None
        return dict(entry[1])


def force_resync_next() -> None:
    """Memory pending set disagreed with DB (claim found nothing):
    make the next empty poll resync from DB instead of trusting memory."""
    global _initialized
    with _lock:
        _initialized = False


# ── Page-fingerprint prefetch (2026-12-18): on image receive, background
# pre-warm also computes this page's fingerprint + fetches the recent
# cache fingerprint index, so a button click can near-duplicate-match
# instantly with zero click-path DB queries. Stored in the same bounded
# prefetch entry as image/cache.
def note_prefetch_fp(unique_id, fp_vec, fp_index) -> None:
    """fp_vec: this page's fingerprint (list|None);
    fp_index: [{file_unique_id, prompt_type, phash}] recent cache rows."""
    if not unique_id:
        return
    now = time.monotonic()
    with _lock:
        entry = _prefetch.get(unique_id) or {'image': None, 'cache': None}
        entry.update(ts=now, fp=fp_vec, fp_index=list(fp_index or []))
        _prefetch[unique_id] = entry
        _prefetch_prune(now)


def get_prefetch_fp(unique_id):
    """(fp_vec, fp_index); (None, []) when no pre-warm happened."""
    if not unique_id:
        return None, []
    with _lock:
        entry = _prefetch.get(unique_id)
        if not entry or time.monotonic() - entry['ts'] > _PREFETCH_TTL:
            return None, []
        return entry.get('fp'), list(entry.get('fp_index') or [])


# Shared fingerprint-index cache: pre-warm fetches the recent cache
# fingerprint list at most once per TTL across all images (egress guard
# as the cache grows); new cache rows join matching within one TTL.
_FP_INDEX_TTL = 300
_fp_index_cache = (0.0, None)


def get_fp_index_cache():
    with _lock:
        ts, index = _fp_index_cache
        if index is not None and time.monotonic() - ts < _FP_INDEX_TTL:
            return list(index)
        return None


def note_fp_index_cache(index) -> None:
    global _fp_index_cache
    with _lock:
        _fp_index_cache = (time.monotonic(), list(index or []))


# ── Recent image uploads (2026-12-19 parallel speed): wake turns in the
# main surface serialize, so staggered clicks each waiting for their own
# wake turn inflate work time (measured q30-33: 24/48/82/114s). When
# several students uploaded images in the last minute, a burst of clicks
# is likely: claim-download then holds a short collect window after the
# first row so near-simultaneous clicks land in ONE wake, which spawns
# parallel subagents. A lone student never pays the window.
_RECENT_UPLOAD_WINDOW = 60
_recent_uploads = {}  # unique_id -> monotonic ts


def note_recent_upload(unique_id) -> None:
    if not unique_id:
        return
    now = time.monotonic()
    with _lock:
        _recent_uploads[str(unique_id)] = now
        for k in [k for k, ts in _recent_uploads.items()
                  if now - ts > _RECENT_UPLOAD_WINDOW]:
            del _recent_uploads[k]


def recent_upload_count() -> int:
    now = time.monotonic()
    with _lock:
        return sum(1 for ts in _recent_uploads.values()
                   if now - ts <= _RECENT_UPLOAD_WINDOW)


# ── Preread notes (2026-12-21 owner rule: image up = pora start) ──
# Student image dilei ekta preread queue row jay; agent type-select er
# agei page pore notes banay. Notes ekhane memory te stash (claim e zero
# DB) + atlasbot_mcq_cache e prompt_type='preread' hishebe save hoy
# (restart er por o thake). Bounded + TTL; miss hole real row image
# diyei normal kaj kore, wait kokhono na.
_PREREAD_TTL = 7200  # 2h: type select sadharonoto minute er moddhe
_PREREAD_MAX = 32
_preread_notes = {}  # unique_id -> (ts, notes str)
_preread_seen = {}   # unique_id -> ts (duplicate preread guard, memory)


def note_preread_notes(unique_id, notes) -> None:
    if not unique_id or not notes:
        return
    now = time.monotonic()
    with _lock:
        _preread_notes[str(unique_id)] = (now, str(notes))
        _preread_seen[str(unique_id)] = now
        for store in (_preread_notes, _preread_seen):
            for k in [k for k, v in store.items()
                      if now - (v[0] if isinstance(v, tuple) else v)
                      > _PREREAD_TTL]:
                del store[k]
            while len(store) > _PREREAD_MAX:
                del store[min(store, key=lambda k: (
                    store[k][0] if isinstance(store[k], tuple)
                    else store[k]))]


def get_preread_notes(unique_id):
    if not unique_id:
        return None
    with _lock:
        entry = _preread_notes.get(str(unique_id))
        if not entry or time.monotonic() - entry[0] > _PREREAD_TTL:
            return None
        return entry[1]


def note_preread_seen(unique_id) -> bool:
    """True if this page already got a preread recently (skip duplicate);
    otherwise mark seen and return False."""
    if not unique_id:
        return True
    now = time.monotonic()
    with _lock:
        ts = _preread_seen.get(str(unique_id))
        if ts and now - ts <= _PREREAD_TTL:
            return True
        _preread_seen[str(unique_id)] = now
        for k in [k for k, t in _preread_seen.items()
                  if now - t > _PREREAD_TTL]:
            del _preread_seen[k]
        return False
