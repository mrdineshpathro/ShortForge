"""Repository discovery: three modes, category queries, freshness windows.

Implements section 02:
  * Hidden Gems : 0-999 stars (MAX_STARS configurable)
  * Popular     : >= 1000 stars
  * Mixed       : both, ranked together

Queries prioritise repositories created within REPO_AGE_DAYS (7) and
expand to 30 days when too few results come back. Forks, archived,
disabled and empty repositories are excluded by default; previously
processed repositories are filtered out via SQLite.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Config
from ..models import RepoCandidate
from .client import GitHubClient, GitHubError

log = logging.getLogger("shortforge.discovery")

# Educational, descriptive search topics per category (section 02).
CATEGORY_QUERIES: dict[str, list[str]] = {
    "cybersecurity": [
        "bug bounty education in:name,description,readme",
        "ethical hacking tutorial in:name,description,readme",
        "cybersecurity tool in:name,description,readme",
        "defensive security tool in:name,description,readme",
        "hardware security education in:name,description,readme",
    ],
    "ai": [
        "local llm in:name,description,readme",
        "ai agent framework in:name,description,readme",
        "uncensored ai model in:name,description,readme",
        "ai model announcement in:name,description,readme",
        "run llm locally in:name,description,readme",
    ],
    "hardware": [
        "open source hardware project in:name,description,readme",
        "hardware hacking education in:name,description,readme",
    ],
    "linux": [
        "linux utility in:name,description,readme",
        "linux terminal tool in:name,description,readme",
    ],
    "developer-tools": [
        "developer tool in:name,description,readme",
        "open source newly released in:name,description,readme",
        "cli tool developer productivity in:name,description,readme",
    ],
}

CATEGORY_ALIASES = {
    "ai": "ai",
    "artificial-intelligence": "ai",
    "llm": "ai",
    "cybersecurity": "cybersecurity",
    "security": "cybersecurity",
    "hacking": "cybersecurity",
    "hardware": "hardware",
    "linux": "linux",
    "devtools": "developer-tools",
    "developer-tools": "developer-tools",
    "developer": "developer-tools",
}


def resolve_category(raw: str | None) -> str | None:
    if not raw:
        return None
    return CATEGORY_ALIASES.get(raw.strip().lower(), raw.strip().lower())


def _iso_days_ago(days: int) -> str:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    return cutoff.strftime("%Y-%m-%d")


def build_queries(cfg: Config, *, category: str | None = None,
                  age_days: int | None = None,
                  min_stars: int | None = None,
                  max_stars: int | None = None) -> list[str]:
    """Build the GitHub search queries for the active discovery mode.

    MAX_STARS bounds ONLY the hidden-gems query; mixed mode still runs a
    separate popular query so large repos are never excluded.
    """
    age = age_days if age_days is not None else cfg.repo_age_days
    created = f"created:>={_iso_days_ago(age)}"

    cats = [resolve_category(category)] if category else list(CATEGORY_QUERIES)
    cats = [c for c in cats if c in CATEGORY_QUERIES]

    queries: list[str] = []

    def star_clause(lo: int | None, hi: int | None) -> str:
        if lo is not None and hi is not None:
            return f"stars:{lo}..{hi}"
        if lo is not None:
            return f"stars:>={lo}"
        if hi is not None:
            return f"stars:0..{hi}"
        return ""

    hidden_hi = max_stars if max_stars is not None else cfg.max_stars
    pop_lo = min_stars if min_stars is not None else cfg.popular_min_stars

    def add(base: str) -> None:
        clause = " ".join(p for p in (base, created, "fork:false", "archived:false")
                          if p)
        if clause not in queries:
            queries.append(clause)

    mode = cfg.discovery_mode
    for cat in cats:
        for base in CATEGORY_QUERIES[cat]:
            if mode in ("hidden", "mixed"):
                sc = star_clause(None, hidden_hi)
                add(f"{base} {sc}".strip())
            if mode in ("popular", "mixed"):
                sc = star_clause(pop_lo, None)
                add(f"{base} {sc}".strip())

    return queries


class DiscoveryResult:
    def __init__(self) -> None:
        self.candidates: list[RepoCandidate] = []
        self.queries_run: list[str] = []
        self.age_days_used: int = 0
        self.expanded: bool = False
        self.errors: list[str] = []

    @property
    def is_empty(self) -> bool:
        return not self.candidates


def _candidate_from_item(item: dict[str, Any]) -> RepoCandidate:
    lic = item.get("license") or {}
    return RepoCandidate(
        github_id=item["id"],
        full_name=item["full_name"],
        html_url=item["html_url"],
        description=(item.get("description") or "")[:500],
        stars=item.get("stargazers_count", 0),
        forks=item.get("forks_count", 0),
        open_issues=item.get("open_issues_count", 0),
        language=item.get("language") or "",
        license=lic.get("spdx_id") or lic.get("name") or "",
        topics=item.get("topics") or [],
        created_at=item.get("created_at", ""),
        updated_at=item.get("updated_at", ""),
        pushed_at=item.get("pushed_at", ""),
        archived=bool(item.get("archived")),
        disabled=bool(item.get("disabled")),
        fork=bool(item.get("fork")),
        homepage=item.get("homepage") or "",
        default_branch=item.get("default_branch", "main"),
    )


def _looks_empty(item: dict[str, Any]) -> bool:
    """Exclude empty repositories (no description and no topics/language)."""
    if item.get("size", 0) == 0 and not item.get("description"):
        return True
    if not item.get("description") and not item.get("topics") \
            and not item.get("language") and item.get("size", 0) < 5:
        return True
    return False


class RepositoryDiscovery:
    def __init__(self, cfg: Config, client: GitHubClient,
                 is_processed=None):
        self.cfg = cfg
        self.client = client
        # callable(github_id) -> bool, supplied by the pipeline (db-backed)
        self.is_processed = is_processed or (lambda _gid: False)

    # ------------------------------------------------------------------
    def discover(self, *, category: str | None = None,
                 min_stars: int | None = None,
                 max_stars: int | None = None,
                 per_query: int = 30,
                 max_results: int = 60) -> DiscoveryResult:
        result = DiscoveryResult()
        seen: set[int] = set()

        ages = [self.cfg.repo_age_days]
        if self.cfg.repo_age_expanded_days > self.cfg.repo_age_days:
            ages.append(self.cfg.repo_age_expanded_days)

        for age_index, age in enumerate(ages):
            queries = build_queries(
                self.cfg, category=category, age_days=age,
                min_stars=min_stars, max_stars=max_stars,
            )
            collected = 0
            for query in queries:
                if len(result.candidates) >= max_results:
                    break
                try:
                    data = self.client.search_repositories(
                        query, per_page=per_query
                    )
                except GitHubError as exc:
                    result.errors.append(f"{query}: {exc}")
                    log.warning("Search failed for %r: %s", query, exc)
                    continue
                result.queries_run.append(query)
                items = data.get("items", [])
                collected += len(items)
                for item in items:
                    if item["id"] in seen:
                        continue
                    if item.get("fork") or item.get("archived") \
                            or item.get("disabled"):
                        continue
                    if _looks_empty(item):
                        continue
                    if self.is_processed(item["id"]):
                        continue
                    seen.add(item["id"])
                    result.candidates.append(_candidate_from_item(item))

            result.age_days_used = age
            if result.candidates and age_index == 0:
                # First window produced results — no need to expand.
                break
            if age_index == 0:
                result.expanded = True
                log.info(
                    "Only %d result(s) within %d days — expanding to %d days.",
                    len(result.candidates), age, self.cfg.repo_age_expanded_days,
                )

        if not result.candidates and not result.errors:
            log.warning(
                "Discovery returned no eligible repositories "
                "(mode=%s, category=%s).",
                self.cfg.discovery_mode, category or "all",
            )
        return result

    # ------------------------------------------------------------------
    def discover_with_readme(self, result: DiscoveryResult, *,
                             check_top: int = 8) -> list[RepoCandidate]:
        """Attach README presence/length for the top-ranked candidates.

        Documentation quality is a ranking signal (section 02), so we only
        pay the extra API calls for the best few candidates.
        """
        checked = 0
        for cand in result.candidates:
            if checked >= check_top:
                break
            try:
                readme = self.client.get_readme(cand.full_name)
            except GitHubError:
                readme = ""
            cand.has_readme = bool(readme and len(readme) > 200)
            cand.score_breakdown["readme_len"] = float(len(readme))
            checked += 1
        return result.candidates
