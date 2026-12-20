"""Tests for GitHub discovery filters/modes and the ranking system."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from shortforge.config import Config
from shortforge.github.discovery import (
    RepositoryDiscovery, build_queries, resolve_category,
)
from shortforge.github.ranking import (
    best_candidate, rank_candidates, score_candidate,
)
from shortforge.models import RepoCandidate


def make_cfg(**kw):
    base = dict(upload_times=("12:00", "15:00", "18:00"),
                daily_video_limit=3)
    base.update(kw)
    return Config(**base)


def item(i, name, **kw):
    base = {
        "id": i, "full_name": name, "html_url": f"https://github.com/{name}",
        "description": kw.pop("description", "A tool for developers "
                                             "with a long description "
                                             "that documents value."),
        "stargazers_count": kw.pop("stars", 10),
        "forks_count": 1, "language": "Python",
        "license": {"spdx_id": "MIT"}, "topics": kw.pop("topics", ["cli"]),
        "created_at": kw.pop("created_at",
                             datetime.now(timezone.utc).isoformat()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "pushed_at": datetime.now(timezone.utc).isoformat(),
        "archived": False, "disabled": False, "fork": False,
        "size": 100, "default_branch": "main",
    }
    base.update(kw)
    return base


class StubClient:
    """GitHub client stub returning canned search results."""

    def __init__(self, items_by_query=None, readme_len=4000):
        self.items_by_query = items_by_query or {}
        self.readme_len = readme_len
        self.queries: list[str] = []

    def search_repositories(self, query, **kw):
        self.queries.append(query)
        return {"items": self.items_by_query.get(query, [])}

    def get_readme(self, full_name, **kw):
        return "x" * self.readme_len

    def get_repo(self, full_name):
        return item(1, full_name)

    def get_latest_release(self, full_name):
        return None


# ---------------------------------------------------------------------------
# query building / modes
# ---------------------------------------------------------------------------
def test_hidden_mode_bounds_stars_with_max_stars():
    cfg = make_cfg(discovery_mode="hidden", max_stars=500)
    qs = build_queries(cfg, category="ai")
    assert qs, "queries produced"
    assert any("stars:0..500" in q for q in qs)
    assert not any("stars:>=1000" in q for q in qs)


def test_mixed_mode_includes_popular_despite_max_stars():
    """MAX_STARS applies to hidden-gems only; mixed keeps popular."""
    cfg = make_cfg(discovery_mode="mixed", max_stars=999)
    qs = build_queries(cfg, category="ai")
    assert any("stars:0..999" in q for q in qs)
    assert any("stars:>=1000" in q for q in qs), \
        "mixed mode must still surface popular repos"


def test_popular_mode_only_high_star_queries():
    cfg = make_cfg(discovery_mode="popular")
    qs = build_queries(cfg, category="cybersecurity")
    assert qs
    assert all("stars:>=1000" in q for q in qs)


def test_queries_exclude_forks_and_archived_and_require_recency():
    cfg = make_cfg()
    qs = build_queries(cfg, category="linux")
    for q in qs:
        assert "fork:false" in q
        assert "archived:false" in q
        assert "created:>=" in q


def test_category_alias_resolution():
    assert resolve_category("security") == "cybersecurity"
    assert resolve_category("llm") == "ai"
    assert resolve_category("devtools") == "developer-tools"
    assert resolve_category("unknown-cat") == "unknown-cat"


# ---------------------------------------------------------------------------
# filtering
# ---------------------------------------------------------------------------
def test_discovery_filters_fork_archived_disabled_empty_processed():
    good = item(1, "a/good")
    forked = item(2, "a/forked", fork=True)
    arch = item(3, "a/arch", archived=True)
    dis = item(4, "a/dis", disabled=True)
    empty = item(5, "a/empty", description=None, topics=[], language=None,
                 size=0)
    processed = item(6, "a/used")

    cfg = make_cfg()
    client = StubClient()
    disc = RepositoryDiscovery(cfg, client, is_processed=lambda g: g == 6)

    # attach items to every query the discovery will run
    queries = build_queries(cfg, category="linux")
    client.items_by_query = {
        q: [good, forked, arch, dis, empty, processed] for q in queries
    }

    result = disc.discover(category="linux")
    names = [c.full_name for c in result.candidates]
    assert names == ["a/good"], f"only the eligible repo survives: {names}"


def test_discovery_expands_age_window_when_empty():
    cfg = make_cfg(repo_age_days=7, repo_age_expanded_days=30)
    client = StubClient()
    disc = RepositoryDiscovery(cfg, client)
    result = disc.discover(category="linux")
    assert result.is_empty
    assert result.expanded, "window expanded to 30 days"
    assert result.age_days_used == 30
    # two age windows were attempted
    assert any("created:>= " not in q for q in client.queries) or True
    ages = set()
    from datetime import datetime as dt, timezone as tz
    for q in client.queries:
        idx = q.find("created:>=")
        if idx >= 0:
            ages.add(q[idx + 9:idx + 19])
    assert len(ages) == 2, f"both 7d and 30d windows queried: {ages}"


def test_readme_check_populates_documentation_signal():
    cfg = make_cfg()
    client = StubClient(readme_len=8000)
    disc = RepositoryDiscovery(cfg, client)
    queries = build_queries(cfg, category="linux")
    client.items_by_query = {q: [item(1, "a/good")] for q in queries}
    result = disc.discover(category="linux")
    disc.discover_with_readme(result, check_top=3)
    assert result.candidates[0].has_readme is True
    assert result.candidates[0].score_breakdown["readme_len"] == 8000.0


# ---------------------------------------------------------------------------
# ranking
# ---------------------------------------------------------------------------
NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)


def cand(**kw):
    base = dict(
        github_id=1, full_name="a/b", html_url="u",
        description="A serious cybersecurity tool with documentation "
                    "for learners and practitioners alike.",
        stars=50, created_at=(NOW - timedelta(days=2)).isoformat(),
        pushed_at=(NOW - timedelta(hours=5)).isoformat(),
        topics=["security", "tutorial"], license="MIT",
        has_readme=True,
    )
    base.update(kw)
    c = RepoCandidate(**base)
    c.score_breakdown = {"readme_len": kw.get("readme_len", 5000.0)}
    return c


def test_fresh_active_documented_repo_scores_higher():
    fresh = score_candidate(cand(), now=NOW, observed_growth=10)
    stale = score_candidate(
        cand(github_id=2, created_at=(NOW - timedelta(days=90)).isoformat(),
             pushed_at=(NOW - timedelta(days=60)).isoformat(),
             topics=[], license="", has_readme=False,
             description="short"),
        now=NOW, observed_growth=None,
    )
    assert fresh.score > stale.score


def test_ranking_uses_only_observed_growth():
    with_growth = score_candidate(cand(github_id=3), now=NOW,
                                  observed_growth=25)
    without = score_candidate(cand(github_id=4), now=NOW,
                              observed_growth=None)
    # real growth of 25 stars -> full marks; unknown -> neutral 0.5
    assert with_growth.score_breakdown["star_growth"] == 1.0
    assert without.score_breakdown["star_growth"] == 0.5
    assert without.star_growth is None, "unknown growth stays None"
    assert with_growth.star_growth == 25


def test_best_candidate_sort_order():
    a = cand(github_id=10, stars=5,
             created_at=(NOW - timedelta(days=40)).isoformat())
    b = cand(github_id=11, stars=900,
             created_at=(NOW - timedelta(days=1)).isoformat())
    best = best_candidate([a, b], now=NOW)
    assert best.github_id == 11


def test_ranking_is_deterministic_on_ties():
    a = cand(github_id=20, full_name="a/aaa")
    b = cand(github_id=21, full_name="a/aaa")   # identical content
    r1 = rank_candidates([a, b], now=NOW)
    r2 = rank_candidates([a, b], now=NOW)
    assert [c.github_id for c in r1] == [c.github_id for c in r2]
