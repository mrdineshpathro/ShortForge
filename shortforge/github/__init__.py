"""GitHub discovery, analysis support and ranking."""

from .client import GitHubClient, GitHubError, GitHubRateLimited
from .discovery import RepositoryDiscovery, DiscoveryResult, build_queries, resolve_category
from .ranking import rank_candidates, best_candidate, score_candidate

__all__ = [
    "GitHubClient", "GitHubError", "GitHubRateLimited",
    "RepositoryDiscovery", "DiscoveryResult", "build_queries", "resolve_category",
    "rank_candidates", "best_candidate", "score_candidate",
]
