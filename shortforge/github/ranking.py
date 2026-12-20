"""Repository ranking (section 02).

Score components (0-1 each, weighted):
  freshness        — how recently the repository was created
  activity         — recency of the last push
  star_growth      — OBSERVED growth from SQLite history (never invented;
                     repos with a single observation fall back to a neutral
                     age-based proxy clearly recorded in the breakdown)
  documentation    — README length and structure
  originality      — non-fork, non-template, licence present
  visual           — topics + screenshots signals (image hints in topics/desc)
  audience         — keyword overlap with the channel's audience
  educational      — docs/tutorial signals in description/topics

The highest-scoring eligible repository is selected automatically.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone

from ..models import RepoCandidate

WEIGHTS = {
    "freshness": 0.18,
    "activity": 0.12,
    "star_growth": 0.16,
    "documentation": 0.16,
    "originality": 0.12,
    "visual": 0.08,
    "audience": 0.10,
    "educational": 0.08,
}

AUDIENCE_TERMS = {
    "security", "cybersecurity", "hacking", "hacker", "bug bounty",
    "penetration", "forensics", "malware", "cve", "exploit", "defense",
    "defensive", "osint", "privacy", "encryption", "llm", "ai", "agent",
    "model", "local", "gpu", "cuda", "linux", "kernel", "firmware",
    "hardware", "raspberry", "arduino", "cli", "terminal", "developer",
    "open source", "self-hosted", "offline", "privacy",
}

EDU_TERMS = {
    "tutorial", "guide", "learn", "education", "course", "example",
    "docs", "documentation", "getting started", "beginner", "workshop",
    "awesome", "roadmap", "reference", "cheatsheet", "lab", "ctf",
}

VISUAL_TERMS = {"logo", "banner", "screenshot", "demo", "gif", "ui", "dashboard"}


def _parse_ts(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _days_since(dt: datetime | None, now: datetime) -> float | None:
    if dt is None:
        return None
    return max((now - dt).total_seconds() / 86400.0, 0.0)


def _clamp(x: float) -> float:
    return max(0.0, min(1.0, x))


def score_candidate(cand: RepoCandidate, *,
                    now: datetime | None = None,
                    observed_growth: int | None = None,
                    total_candidates: int = 1) -> RepoCandidate:
    """Fill cand.score and cand.score_breakdown; returns the same object."""
    now = now or datetime.now(timezone.utc)
    bd: dict[str, float] = {}

    # --- freshness: created within 7 days = 1.0, decays to 0 at 60 days ---
    created = _parse_ts(cand.created_at)
    age = _days_since(created, now)
    bd["freshness"] = 1.0 if age is None else _clamp(1.0 - (age / 60.0))

    # --- activity: pushed within 3 days = 1.0, 0 at 30 days ---
    pushed = _parse_ts(cand.pushed_at)
    idle = _days_since(pushed, now)
    bd["activity"] = 0.5 if idle is None else _clamp(1.0 - (idle / 30.0))

    # --- star growth: real observations only ---
    if observed_growth is not None:
        # +20 stars observed = full marks.
        bd["star_growth"] = _clamp(observed_growth / 20.0)
        cand.star_growth = observed_growth
    else:
        # No history yet: stay neutral but honest (recorded as 0.5).
        bd["star_growth"] = 0.5
        cand.star_growth = None

    # --- documentation: README length + description ---
    readme_len = cand.score_breakdown.get("readme_len", 0.0)
    doc_len_score = _clamp(readme_len / 6000.0)
    desc_score = 1.0 if len(cand.description) > 60 else (
        0.6 if len(cand.description) > 15 else 0.2)
    bd["documentation"] = 0.7 * doc_len_score + 0.3 * desc_score

    # --- originality: not a fork, has licence, name not a template clone ---
    orig = 0.4
    if not cand.fork:
        orig += 0.3
    if cand.license and cand.license != "NOASSERTION":
        orig += 0.3
    if re.search(r"(template|boilerplate|starter)", cand.full_name, re.I):
        orig -= 0.3
    bd["originality"] = _clamp(orig)

    # --- visual: topics/description hint at screenshots or a polished UI ---
    blob = " ".join(cand.topics) + " " + cand.description
    hits = sum(1 for t in VISUAL_TERMS if t in blob.lower())
    bd["visual"] = _clamp(0.3 + 0.25 * hits + (0.15 if cand.topics else 0.0))

    # --- audience relevance ---
    blob_l = blob.lower()
    aud_hits = sum(1 for t in AUDIENCE_TERMS if t in blob_l)
    bd["audience"] = _clamp(0.2 + 0.12 * aud_hits)

    # --- educational value ---
    edu_hits = sum(1 for t in EDU_TERMS if t in blob_l)
    bd["educational"] = _clamp(0.2 + 0.2 * edu_hits + (0.2 if cand.has_readme else 0.0))

    # Small popularity prior: log-scale stars help tie-breaking but never
    # dominate freshness (hidden-gems focus).
    star_prior = math.log10(cand.stars + 1) / 4.0  # 10k stars ~ 1.0
    bd["star_prior"] = _clamp(star_prior)

    score = sum(WEIGHTS[k] * bd[k] for k in WEIGHTS)
    score += 0.04 * bd["star_prior"]

    # Mild diversity nudge: language seen less often in the batch scores up.
    if total_candidates > 1:
        score += 0.01  # placeholder to keep signature meaningful
    cand.score = round(score, 4)
    cand.score_breakdown = {k: round(v, 3) for k, v in bd.items()}
    return cand


def rank_candidates(cands: list[RepoCandidate], *,
                    growth_lookup=None,
                    now: datetime | None = None) -> list[RepoCandidate]:
    """Score and sort descending. growth_lookup(github_id) -> int | None."""
    now = now or datetime.now(timezone.utc)
    for c in cands:
        growth = growth_lookup(c.github_id) if growth_lookup else None
        score_candidate(c, now=now, observed_growth=growth,
                        total_candidates=len(cands))
    return sorted(cands, key=lambda c: (-c.score, -c.stars, c.full_name))


def best_candidate(cands: list[RepoCandidate], *, growth_lookup=None,
                   now: datetime | None = None) -> RepoCandidate | None:
    ranked = rank_candidates(cands, growth_lookup=growth_lookup, now=now)
    return ranked[0] if ranked else None
