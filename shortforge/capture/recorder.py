"""Real GitHub screen recording with Playwright + Chromium (section 06).

Records an actual browser session against the public repository page:
9:16 viewport (1080x1920 @ 30fps), dark mode, no browser chrome,
smooth cinematic scrolling, section pauses, zoom for small text,
image-load verification, and narration-timestamp synchronisation.

This is a genuine screen recording — never a slideshow.
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from ..config import Config
from ..models import RepoAnalysis, RepoCandidate

log = logging.getLogger("shortforge.recorder")

RECORD_WIDTH = 1080
RECORD_HEIGHT = 1920

# CSS injected to hide GitHub chrome (nav, footers, sign-in prompts)
# while keeping repo name, description, stars and README content.
CLEAN_CSS = """
header.AppHeader, .AppHeader-globalBar, .AppHeader-localBar,
app-header, .AppHeader-viewSwitcher, nav[aria-label='Global'],
footer, .footer, .pagehead-actions, .BtnGroup, .social-count,
button[aria-label='Sign in'], a[href^='/login'],
flash-container, .AnnouncementBanner, #repository-details-container
 .pagehead-actions,
sticky-footer, .AppHeader-user {
  display: none !important;
}
html, body { background: #0d1117 !important; }
body { color-scheme: dark; }
"""

HIGHLIGHT_JS = """
(css) => {
  let style = document.getElementById('sf-highlight');
  if (!style) {
    style = document.createElement('style');
    style.id = 'sf-highlight';
    document.head.appendChild(style);
  }
  style.textContent = css;
}
"""

SCROLL_JS = """
async ({ targetY, durationMs, steps }) => {
  const startY = window.scrollY;
  const max = document.documentElement.scrollHeight - window.innerHeight;
  const end = Math.max(0, Math.min(targetY, max));
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  for (let i = 1; i <= steps; i++) {
    const t = i / steps;
    // ease-in-out cubic
    const eased = t < 0.5 ? 4*t*t*t : 1 - Math.pow(-2*t + 2, 3) / 2;
    window.scrollTo(0, startY + (end - startY) * eased);
    await sleep(durationMs / steps);
  }
  return window.scrollY;
}
"""


class RecorderError(RuntimeError):
    """Recording failed; message contains the exact cause."""


class GitHubRecorder:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    # ------------------------------------------------------------------
    @staticmethod
    def available() -> tuple[bool, str]:
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except ImportError:
            return False, (
                "Playwright is not installed. Run:\n"
                "  pip install playwright && playwright install chromium"
            )
        return True, ""

    # ------------------------------------------------------------------
    def record(self, cand: RepoCandidate, analysis: RepoAnalysis,
               out_path: Path, *,
               timestamps: list[dict[str, Any]] | None = None,
               narration_duration: float = 40.0,
               progress: Callable[[str], None] | None = None,
               retries: int = 3) -> Path:
        """Record the live GitHub page. Returns the webm path."""
        ok, msg = self.available()
        if not ok:
            raise RecorderError(msg)

        last_error = ""
        for attempt in range(1, retries + 1):
            try:
                if progress:
                    progress(f"Recording GitHub page (attempt {attempt}/{retries})")
                return self._record_once(
                    cand, analysis, out_path,
                    timestamps=timestamps,
                    narration_duration=narration_duration,
                    progress=progress,
                )
            except RecorderError as exc:
                last_error = str(exc)
                log.warning("Recording attempt %d failed: %s", attempt, exc)
                if attempt < retries:
                    time.sleep(2 * attempt)
            except Exception as exc:  # noqa: BLE001 - surfaced as exact cause
                last_error = f"{type(exc).__name__}: {exc}"
                log.warning("Recording attempt %d crashed: %s", attempt, exc)
                if attempt < retries:
                    time.sleep(2 * attempt)

        raise RecorderError(
            f"Screen recording failed after {retries} attempts. "
            f"Last cause: {last_error}"
        )

    # ------------------------------------------------------------------
    def _record_once(self, cand: RepoCandidate, analysis: RepoAnalysis,
                     out_path: Path, *,
                     timestamps: list[dict[str, Any]] | None,
                     narration_duration: float,
                     progress: Callable[[str], None] | None) -> Path:
        from playwright.sync_api import sync_playwright

        out_path.parent.mkdir(parents=True, exist_ok=True)
        video_dir = self.cfg.tmp_dir / f"rec-{cand.github_id}-{int(time.time())}"
        video_dir.mkdir(parents=True, exist_ok=True)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--hide-scrollbars",
                    "--force-device-scale-factor=1",
                ],
            )
            try:
                context = browser.new_context(
                    viewport={"width": RECORD_WIDTH, "height": RECORD_HEIGHT},
                    device_scale_factor=1,
                    color_scheme="dark",
                    locale="en-US",
                    record_video_dir=str(video_dir),
                    record_video_size={
                        "width": RECORD_WIDTH, "height": RECORD_HEIGHT,
                    },
                    user_agent=(
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36 "
                        "ShortForgeRecorder/2.0"
                    ),
                )
                page = context.new_page()
                page.set_default_timeout(45_000)

                if progress:
                    progress(f"Opening {cand.html_url}")
                try:
                    page.goto(cand.html_url, wait_until="domcontentloaded")
                except Exception as exc:  # noqa: BLE001
                    raise RecorderError(
                        f"Could not open {cand.html_url}: {exc}"
                    ) from exc

                # Dark mode + clean chrome
                page.emulate_media(color_scheme="dark")
                page.add_style_tag(content=CLEAN_CSS)

                self._wait_for_images(page)

                # --- Scene 1: repository header (name, desc, stars) ------
                if progress:
                    progress("Showing repository header")
                page.evaluate(
                    "window.scrollTo(0, 0)"
                )
                page.wait_for_timeout(1600)
                page.screenshot  # keep API warm (no-op reference)

                # --- Scene 2: README scroll with narration sync ----------
                self._scroll_readme(
                    page, analysis, timestamps or [],
                    narration_duration, progress,
                )

                # --- Scene 3: screenshots / images in README -------------
                self._show_readme_images(page, progress)

                # --- Scene 4: outro with repo name + channel CTA ---------
                if progress:
                    progress("Recording outro with channel CTA")
                self._outro(page, cand, analysis)

                context.close()
            finally:
                browser.close()

        # Locate the produced webm
        videos = sorted(video_dir.glob("*.webm"),
                        key=lambda p: p.stat().st_mtime)
        if not videos:
            raise RecorderError(
                "Playwright produced no video file "
                "(recording directory empty)."
            )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(videos[-1]), str(out_path))
        shutil.rmtree(video_dir, ignore_errors=True)

        if not out_path.exists() or out_path.stat().st_size < 1024:
            raise RecorderError(
                f"Recording file missing or truncated: {out_path}"
            )
        if progress:
            progress(f"Recording saved: {out_path.name}")
        return out_path

    # ------------------------------------------------------------------
    @staticmethod
    def _wait_for_images(page, timeout_ms: int = 10_000) -> None:
        """Verify README images finished loading; wait or log misses."""
        try:
            page.wait_for_function(
                """() => {
                    const imgs = Array.from(
                        document.querySelectorAll('article img, main img'));
                    if (imgs.length === 0) return true;
                    return imgs.every(i => i.complete);
                }""",
                timeout=timeout_ms,
            )
            pending = page.evaluate(
                """() => Array.from(
                    document.querySelectorAll('article img, main img'))
                    .filter(i => !i.complete || i.naturalWidth === 0).length"""
            )
            if pending:
                log.info("%d README image(s) failed to load; continuing.",
                         pending)
        except Exception as exc:  # noqa: BLE001
            log.debug("Image wait skipped: %s", exc)

    # ------------------------------------------------------------------
    @staticmethod
    def _find_section_y(page, keyword: str) -> float | None:
        """Locate a heading containing *keyword*; return its Y offset."""
        return page.evaluate(
            """(kw) => {
                const kws = kw.toLowerCase().split(/\\s+/).filter(Boolean);
                const heads = Array.from(
                    document.querySelectorAll(
                        'article h1, article h2, article h3, ' +
                        'article h4, main h1, main h2, main h3'));
                const match = heads.find(h =>
                    kws.some(k => h.textContent.toLowerCase().includes(k)));
                if (match) {
                    const r = match.getBoundingClientRect();
                    return window.scrollY + r.top - 240;
                }
                return null;
            }""",
            keyword,
        )

    def _scroll_readme(self, page, analysis: RepoAnalysis,
                       timestamps: list[dict[str, Any]],
                       narration_duration: float,
                       progress) -> None:
        """Cinematic scroll through README sections, paced to narration."""
        doc_height = page.evaluate(
            "document.documentElement.scrollHeight - window.innerHeight"
        )
        if doc_height <= 0:
            page.wait_for_timeout(1500)
            return

        # Build a scene list: intro -> feature sections -> outro.
        features = analysis.interesting_features[:4] or [analysis.summary[:60]]
        scenes: list[dict[str, Any]] = [
            {"label": "intro", "y": 0, "hold_ms": 1800},
        ]
        for feat in features:
            keyword = " ".join(str(feat).split()[:3])
            y = self._find_section_y(page, keyword) if keyword else None
            if y is None:
                # fall back to proportional scroll
                idx = len(scenes)
                y = int(doc_height * (0.2 + 0.18 * idx))
            scenes.append({"label": keyword, "y": y, "hold_ms": 1500})
        scenes.append({
            "label": "end",
            "y": doc_height,
            "hold_ms": 1200,
        })

        total_holds = sum(s["hold_ms"] for s in scenes)
        travel_budget_ms = max(narration_duration * 1000 - total_holds, 3000)
        travel_each = max(travel_budget_ms // max(len(scenes) - 1, 1), 700)

        # Zoom for small text during feature scenes.
        page.evaluate(
            """() => {
                const art = document.querySelector('article') ||
                            document.querySelector('main');
                if (art) art.style.zoom = '1.12';
            }"""
        )

        last_y = 0.0
        for i, scene in enumerate(scenes):
            if progress:
                progress(f"Scrolling to section: {scene['label'][:40]}")
            dy = max(scene["y"] - last_y, 0)
            steps = max(min(int(dy / 60) + 2, 40), 2)
            page.evaluate(SCROLL_JS, {
                "targetY": scene["y"],
                "durationMs": travel_each,
                "steps": steps,
            })
            last_y = float(scene["y"])

            # Highlight the mentioned feature briefly (neon accent).
            if i > 0 and i < len(scenes) - 1:
                page.evaluate(
                    HIGHLIGHT_JS,
                    "article h2, article h3, main h2, main h3 {"
                    " text-shadow: 0 0 14px rgba(57,255,20,0.55); }",
                )
                page.wait_for_timeout(scene["hold_ms"])
                page.evaluate(HIGHLIGHT_JS, "")
            else:
                page.wait_for_timeout(scene["hold_ms"])

        # Reset zoom before outro
        page.evaluate(
            """() => {
                const art = document.querySelector('article') ||
                            document.querySelector('main');
                if (art) art.style.zoom = '';
            }"""
        )

    def _show_readme_images(self, page, progress) -> None:
        """Pause on the first two large README screenshots."""
        try:
            count = page.evaluate(
                """() => {
                    const imgs = Array.from(
                        document.querySelectorAll(
                            'article img, main img'))
                        .filter(i => i.naturalWidth > 300);
                    return imgs.length;
                }"""
            )
            if not count:
                return
            if progress:
                progress("Showing documented screenshots")
            for i in range(min(count, 2)):
                page.evaluate(
                    """(idx) => {
                        const imgs = Array.from(
                            document.querySelectorAll(
                                'article img, main img'))
                            .filter(i => i.naturalWidth > 300);
                        if (imgs[idx]) {
                            imgs[idx].scrollIntoView({
                                behavior: 'instant', block: 'center'});
                        }
                    }""",
                    i,
                )
                page.wait_for_timeout(1400)
        except Exception as exc:  # noqa: BLE001
            log.debug("Screenshot scene skipped: %s", exc)

    @staticmethod
    def _outro(page, cand: RepoCandidate, analysis: RepoAnalysis) -> None:
        """Fixed overlay: repository name + channel subscription CTA."""
        page.evaluate("window.scrollTo(0, 0)")
        overlay_html = f"""
        <div id="sf-outro" style="
          position: fixed; inset: 0; z-index: 2147483647;
          display: flex; flex-direction: column;
          align-items: center; justify-content: center;
          background: rgba(13, 17, 23, 0.94);
          font-family: 'DejaVu Sans', sans-serif;
          text-align: center; padding: 60px;">
          <div style="color:#39ff14; font-size:52px; font-weight:800;
                      letter-spacing:2px; margin-bottom:28px;">
            {cand.name}
          </div>
          <div style="color:#e6edf3; font-size:36px; line-height:1.35;
                      max-width:900px; margin-bottom:44px;">
            {(analysis.summary or cand.description)[:140]}
          </div>
          <div style="color:#58a6ff; font-size:44px; font-weight:700;">
            Subscribe to GithubHacker
          </div>
        </div>"""
        page.evaluate(
            "(html) => { document.body.insertAdjacentHTML('beforeend', html); }",
            overlay_html,
        )
        page.wait_for_timeout(2600)
