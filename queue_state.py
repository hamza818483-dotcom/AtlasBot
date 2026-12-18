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
        if _resync_in_flight:
            _added_during_resync.add(int(qid))


def note_left_pending(qid: int) -> None:
    with _lock:
        _pending_ids.discard(int(qid))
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
