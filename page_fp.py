"""Page fingerprint for near-duplicate MCQ-cache matching (2026-12-18).

Dense Bengali text pages defeat classic pHash/dHash: different pages of
the same book share layout, so low-frequency hashes of DIFFERENT pages
land closer than cropped copies of the SAME page (validated 2026-12-18
on 29 book pages: whole8 diff-min 12.5% hamming vs same-page crop 25%).

What separates is a high-resolution ink-density grid: crop to the dark
-pixel bounding box, box-average to 40x40 grayscale ink fractions,
mean-center + L2-normalize, cosine distance. Validated on the same 29
pages (406 different-page pairs, transforms of 4 sources):
  same page, resize/jpeg55/brightness/contrast/dark: dist <= 0.0128
  different pages, closest pair:                     dist >= 0.0262
  same page cropped/rotated/bordered:                dist >= ~0.03 (miss)
So MATCH_THRESHOLD=0.016 catches same-framing re-sends (recompressed,
resized, brightness-shifted) and safely MISSES re-photographed/cropped
pages, which fall back to the normal queue. A miss costs nothing; a
false match would send another page's MCQs, so the threshold stays
strict and callers must also apply the ambiguity guard (second-best
different page must be > AMBIGUITY_MIN).
"""
import base64
import math
from io import BytesIO

from PIL import Image

GRID = 40
MATCH_THRESHOLD = 0.016
AMBIGUITY_MIN = 0.024


def fingerprint(image_bytes):
    """bytes -> normalized list[float] (GRID*GRID), or None on failure."""
    try:
        im = Image.open(BytesIO(image_bytes)).convert('L')
        # Dark-pixel bbox on a downscaled copy (cheap), crop original to it
        # so white margins / border padding do not shift the grid.
        small = im.resize((max(1, im.width // 4), max(1, im.height // 4)),
                          Image.LANCZOS)
        bb = small.point(lambda p: 255 if p < 160 else 0).getbbox()
        if bb:
            sx = im.width / small.width
            sy = im.height / small.height
            im = im.crop((int(bb[0] * sx), int(bb[1] * sy),
                          int(bb[2] * sx), int(bb[3] * sy)))
        px = list(im.resize((GRID, GRID), Image.BOX).getdata())
        vec = [1.0 - p / 255.0 for p in px]
        mean = sum(vec) / len(vec)
        vec = [v - mean for v in vec]
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return None
        return [v / norm for v in vec]
    except Exception:
        return None


def encode(vec):
    """Normalized vector -> compact base64 int8 string for DB storage."""
    if not vec:
        return None
    mx = max(abs(v) for v in vec) or 1.0
    raw = bytes((max(-120, min(120, round(v / mx * 120))) + 128)
                for v in vec)
    return 'v1:' + base64.b64encode(raw).decode()


def decode(text):
    """Stored string -> normalized vector, or None if unusable."""
    try:
        if not text or not text.startswith('v1:'):
            return None
        raw = base64.b64decode(text[3:])
        if len(raw) != GRID * GRID:
            return None
        vec = [b - 128 for b in raw]
        norm = math.sqrt(sum(v * v for v in vec))
        if norm == 0:
            return None
        return [v / norm for v in vec]
    except Exception:
        return None


def distance(a, b):
    """Cosine distance of two normalized fingerprints."""
    return 1.0 - sum(x * y for x, y in zip(a, b))


def best_match(vec, candidates):
    """candidates: iterable of (key, stored_phash_text).
    Returns (key, dist) only for a strict, unambiguous match, else None.
    Ambiguity guard: the second-best DIFFERENT key must be farther than
    AMBIGUITY_MIN, so two similar pages can never both look plausible."""
    if not vec:
        return None
    scored = []
    for key, text in candidates:
        other = decode(text)
        if other is not None:
            scored.append((distance(vec, other), key))
    if not scored:
        return None
    scored.sort(key=lambda s: s[0])
    best_dist, best_key = scored[0]
    if best_dist > MATCH_THRESHOLD:
        return None
    for dist, key in scored[1:]:
        if key != best_key:
            if dist <= AMBIGUITY_MIN:
                return None
            break
    return best_key, best_dist


def best_match_vecs(vec, candidates):
    """best_match with pre-decoded candidate vectors [(key, vec)] —
    decode happens in background pre-warm, click path stays arithmetic."""
    if not vec:
        return None
    scored = sorted((distance(vec, other), key)
                    for key, other in candidates if other)
    if not scored:
        return None
    best_dist, best_key = scored[0]
    if best_dist > MATCH_THRESHOLD:
        return None
    for dist, key in scored[1:]:
        if key != best_key:
            if dist <= AMBIGUITY_MIN:
                return None
            break
    return best_key, best_dist
