"""ASCII startup banner and branding (section 16)."""

from __future__ import annotations

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.text import Text

BANNER_ART = r"""
 ____  _                _ _____
/ ___|| | __ _ _ __ ___ | |_   _|__ _ __ _ __ ___
\___ \| |/ _` | '_ ` _ \| | | |/ _ \ '__| '_ ` _ \
 ___) | | (_| | | | | | | | | |  __/ |  | | | | | |
|____/|_|\__,_|_| |_| |_|_| |_|\___|_|  |_| |_| |_|
"""

BANNER_SUB = (
    "AI-Powered YouTube Shorts Automation\n"
    "Developed by Dinesh Pathro"
)


def show_banner(console: Console | None = None) -> None:
    console = console or Console()
    art = Text(BANNER_ART, style="bold green")
    sub = Text(BANNER_SUB + "\n", style="bold white")
    links = Text(
        "YouTube:   https://www.youtube.com/@GithubHacker\n"
        "GitHub:    https://github.com/mrdineshpathro\n"
        "Instagram: https://www.instagram.com/mr_dineshpatro\n"
        "Coffee:    https://buymeacoffee.com/mrdineshpathro",
        style="cyan underline",
    )
    console.print(Panel(
        Text.assemble(art, sub, links),
        title="[bold yellow]ShortForge v2.0[/]",
        subtitle="[dim]v2.0[/]",
        border_style="green",
        expand=False,
    ))


def show_welcome(console: Console | None = None) -> None:
    console = console or Console()
    console.print(
        Panel(
            Markdown(
                "**ShortForge v2.0** — fully automated YouTube Shorts "
                "generation.\n\n"
                "Next steps: `shortforge setup` → `shortforge doctor` → "
                "`shortforge run --send`"
            ),
            border_style="blue",
        )
    )
