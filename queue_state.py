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
