"""Video processing: FFmpeg editing, captions and validation."""

from .ffmpeg_utils import (
    FfmpegError, probe, media_duration, video_size, has_audio,
    encoder_for, convert_recording, run_ffmpeg,
)
from .captions import build_captions, build_chunks, build_ass
from .editor import VideoEditor, RenderError
from .validator import validate_video, ValidationReport

__all__ = [
    "FfmpegError", "probe", "media_duration", "video_size", "has_audio",
    "encoder_for", "convert_recording", "run_ffmpeg",
    "build_captions", "build_chunks", "build_ass",
    "VideoEditor", "RenderError",
    "validate_video", "ValidationReport",
]
