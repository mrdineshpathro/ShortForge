"""Shared dataclasses used across ShortForge modules."""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


# Processing states (section 13)
class Stage:
    DISCOVERED = "DISCOVERED"
    ANALYZING = "ANALYZING"
    SCRIPT_GENERATED = "SCRIPT_GENERATED"
    VOICE_GENERATED = "VOICE_GENERATED"
    RECORDING = "RECORDING"
    RENDERING = "RENDERING"
    VALIDATING = "VALIDATING"
    READY = "READY"
    UPLOADING = "UPLOADING"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"

    ORDER = [
        DISCOVERED, ANALYZING, SCRIPT_GENERATED, VOICE_GENERATED,
        RECORDING, RENDERING, VALIDATING, READY, UPLOADING,
        DELIVERED, FAILED,
    ]

    TERMINAL = {DELIVERED, FAILED}


@dataclass
class RepoCandidate:
    """A repository returned by GitHub discovery, before deep analysis."""
    github_id: int
    full_name: str
    html_url: str
    description: str = ""
    stars: int = 0
    forks: int = 0
    open_issues: int = 0
    language: str = ""
    license: str = ""
    topics: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    pushed_at: str = ""
    archived: bool = False
    disabled: bool = False
    fork: bool = False
    has_readme: bool = False
    homepage: str = ""
    default_branch: str = "main"
    # filled by ranking
    score: float = 0.0
    score_breakdown: dict[str, float] = field(default_factory=dict)
    star_growth: int | None = None   # observed growth, None if unknown

    @property
    def owner(self) -> str:
        return self.full_name.split("/")[0]

    @property
    def name(self) -> str:
        return self.full_name.split("/")[-1]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RepoAnalysis:
    """Structured result of local-AI repository analysis."""
    full_name: str
    summary: str = ""
    what_it_does: str = ""
    problem_it_solves: str = ""
    interesting_features: list[str] = field(default_factory=list)
    target_audience: str = ""
    differentiators: str = ""
    limitations: str = ""
    educational_uses: list[str] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    languages: list[str] = field(default_factory=list)
    verified_claims: list[str] = field(default_factory=list)
    category: str = "developer-tools"   # drives CTA wording
    key_terms: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RepoAnalysis":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class GeneratedScript:
    """Voiceover script with metadata for duration control."""
    text: str
    hook: str = ""
    hooks_generated: list[str] = field(default_factory=list)
    selected_hook_index: int = 0
    word_count: int = 0
    cta: str = ""
    duration_target: int = 40
    category: str = "developer-tools"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SeoBundle:
    titles: list[str] = field(default_factory=list)      # exactly 2
    description: str = ""
    tags: list[str] = field(default_factory=list)        # 20
    hashtags: list[str] = field(default_factory=list)    # 10
    pinned_comment: str = ""
    thumbnail_prompt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def titles_txt(self) -> str:
        return "\n".join(self.titles)


@dataclass
class AudioSegment:
    text: str
    start: float
    end: float
    file: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class VoiceResult:
    wav_path: str
    mp3_path: str
    duration: float
    segments: list[AudioSegment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "wav_path": self.wav_path,
            "mp3_path": self.mp3_path,
            "duration": self.duration,
            "segments": [s.to_dict() for s in self.segments],
        }
