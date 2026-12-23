"""ShortForge — AI-powered YouTube Shorts automation.

Fully local pipeline: GitHub discovery -> Ollama analysis -> Piper voice ->
Playwright screen recording -> FFmpeg editing -> Telegram delivery.
"""

__version__ = "2.8.4"
__author__ = "Dinesh Pathro"
__channel__ = "GithubHacker"

APP_NAME = "ShortForge"
UPDATE_REPO_DEFAULT = "mrdineshpathro/ShortForge"

# Stable launcher that wraps every job entry point (update-before-start).
LAUNCHER_FILENAME = "shortforge_launcher.py"
