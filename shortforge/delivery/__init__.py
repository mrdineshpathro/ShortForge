"""Telegram delivery with precise diagnostics and restart-safe retries."""

from .telegram import (
    TelegramClient, DeliveryManager, SentMessage,
    TelegramError, TelegramAuthError, TelegramPermissionError,
    TelegramBadRequest, TelegramTooLarge, TelegramRateLimit,
    TelegramServerBusy, TelegramNetworkError,
    MAX_VIDEO_BYTES, DELIVERY_KINDS,
)

__all__ = [
    "TelegramClient", "DeliveryManager", "SentMessage",
    "TelegramError", "TelegramAuthError", "TelegramPermissionError",
    "TelegramBadRequest", "TelegramTooLarge", "TelegramRateLimit",
    "TelegramServerBusy", "TelegramNetworkError",
    "MAX_VIDEO_BYTES", "DELIVERY_KINDS",
]
