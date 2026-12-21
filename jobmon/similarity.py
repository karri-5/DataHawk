"""Tells whether two postings have (nearly) the same description.

Used for ONE decision: may two postings be shown as a single Excel row? Two postings are only
merged when the company, the normalised title, the experience, the sponsorship statement AND the
description all agree - never on title alone (a company can have several different openings with
the same title and different requirements).

Each description is reduced to a small "bottom-k sketch": the k smallest hashes of its 5-word
shingles. Two sketches give a good estimate of how much text the postings share, and a sketch is
only ~600 bytes, so it can be stored in the database for every job.
"""
from __future__ import annotations

import re
import zlib

K = 64
SHINGLE = 5
MIN_WORDS = 40          # too little text to say anything: no sketch (such a posting is never merged)


def sketch(text: str, k: int = K) -> str:
    words = re.findall(r"[a-z]+", (text or "").lower())      # digits dropped: salary ranges differ per city
    if len(words) < MIN_WORDS:
        return ""
    hashes = {zlib.crc32(" ".join(words[i:i + SHINGLE]).encode()) for i in range(len(words) - SHINGLE + 1)}
    return ",".join(f"{h:08x}" for h in sorted(hashes)[:k])


def similarity(a: str, b: str, k: int = K) -> float:
    """Estimated share of text two sketches have in common (0..1). Missing sketch -> 0."""
    if not a or not b:
        return 0.0
    sa, sb = set(a.split(",")), set(b.split(","))
    union = sorted(sa | sb)[:k]
    if not union:
        return 0.0
    return sum(1 for h in union if h in sa and h in sb) / len(union)
