"""Semantic version comparison for release updates (section 17)."""

from __future__ import annotations

import re
from dataclasses import dataclass

SEMVER_RE = re.compile(
    r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
    r"(?:-(?P<pre>[0-9A-Za-z.-]+))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str) -> "Version":
        m = SEMVER_RE.match((text or "").strip().lstrip("vV"))
        if not m:
            raise ValueError(f"Invalid semantic version: {text!r}")
        pre = tuple(m.group("pre").split(".")) if m.group("pre") else ()
        return cls(int(m.group("major")), int(m.group("minor")),
                   int(m.group("patch")), pre)

    @property
    def is_prerelease(self) -> bool:
        return bool(self.prerelease)

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            base += "-" + ".".join(self.prerelease)
        return base


def is_newer(candidate: str, current: str) -> bool:
    """True only when *candidate* is a newer STABLE release.

    Drafts/prereleases and downgrades are ignored by callers using this.
    """
    try:
        c = Version.parse(candidate)
        cur = Version.parse(current)
    except ValueError:
        return False
    if c.is_prerelease:
        return False
    if cur.is_prerelease:
        # a stable release always beats a prerelease baseline
        return (c.major, c.minor, c.patch) != (cur.major, cur.minor, cur.patch) \
            or not cur.is_prerelease
    return c > cur
