"""Real browser screen recording (Playwright)."""

from .recorder import GitHubRecorder, RecorderError

__all__ = ["GitHubRecorder", "RecorderError"]
