"""Real GitHub screen recording with Playwright + Chromium (section 06).

Records an actual browser session against the public repository page:
9:16 viewport (1080x1920 @ 30fps), dark mode, no browser chrome,
smooth cinematic scrolling, section pauses, zoom for small text,
image-load verification, and narration-timestamp synchronisation.

This is a genuine screen recording — never a slideshow.
"""

from __future__ import annotations

import base64
import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from ..config import Config, resolve_capture_backend
from ..hardware import find_tool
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


def _is_missing_browser(exc: BaseException) -> bool:
    """True for Playwright's deterministic 'browser not downloaded'.

    Retries cannot fix a missing binary (the run failed with the same
    error 3×) — the recorder must install it once instead.
    """
    text = str(exc)
    return ("Executable doesn't exist" in text
            or "download new browsers" in text
            or "Please run the following command" in text)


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
    @staticmethod
    def browser_installed() -> tuple[bool, str]:
        """Probe the chromium binary the installed Playwright expects.

        An importable package is NOT enough: pip upgrades change the
        expected browser build and the cache goes stale — the exact
        failure that killed runs ("Executable doesn't exist …
        chromium_headless_shell-1260 …").
        """
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return False, "playwright package not installed"
        try:
            pw = sync_playwright().start()
            try:
                exe = Path(pw.chromium.executable_path)
            finally:
                pw.stop()
        except Exception as exc:  # noqa: BLE001
            return False, str(exc).splitlines()[0][:160]
        if exe.exists():
            return True, ""
        return False, (
            f"browser binary missing ({exe.name}) — run: "
            "python -m playwright install chromium"
        )

    @staticmethod
    def _install_browser(
            progress: Callable[[str], None] | None = None) -> None:
        """One-time `playwright install chromium` (raises with guidance)."""
        if progress:
            progress("Playwright browser missing — installing chromium "
                     "(one-time download)…")
        log.info("Playwright browser binary missing; running "
                 "`python -m playwright install chromium`")
        hint = ("Run manually: `python -m playwright install chromium` "
                "— or set CAPTURE_BACKEND=card for offline rendering.")
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "playwright", "install", "chromium"],
                capture_output=True, text=True, timeout=900,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RecorderError(
                f"Playwright browser install failed ({exc}). {hint}"
            ) from exc
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-400:]
            raise RecorderError(
                f"Playwright browser install failed: {tail}. {hint}"
            )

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
        browser_repaired = False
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
                repaired = False
                if not browser_repaired and _is_missing_browser(exc):
                    # Deterministic env problem — retrying changes
                    # nothing. Install the browser once, then retry.
                    browser_repaired = True
                    repaired = True
                    self._install_browser(progress=progress)
                if attempt < retries and not repaired:
                    time.sleep(2 * attempt)
            except Exception as exc:  # noqa: BLE001 - surfaced as exact cause
                last_error = f"{type(exc).__name__}: {exc}"
                log.warning("Recording attempt %d crashed: %s", attempt, exc)
                repaired = False
                if not browser_repaired and _is_missing_browser(exc):
                    browser_repaired = True
                    repaired = True
                    self._install_browser(progress=progress)
                if attempt < retries and not repaired:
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
        backend = resolve_capture_backend(self.cfg)
        if backend == "card":
            return self._record_card(
                cand, analysis, out_path,
                narration_duration=narration_duration,
                progress=progress,
            )
        if backend == "cdp":
            return self._record_cdp(
                cand, analysis, out_path,
                timestamps=timestamps,
                narration_duration=narration_duration,
                progress=progress,
            )
        return self._record_local(
            cand, analysis, out_path,
            timestamps=timestamps,
            narration_duration=narration_duration,
            progress=progress,
        )

    # ------------------------------------------------------------------ #
    def _record_card(self, cand: RepoCandidate, analysis: RepoAnalysis,
                     out_path: Path, *,
                     narration_duration: float,
                     progress: Callable[[str], None] | None) -> Path:
        """Offline metadata card (CAPTURE_BACKEND=card, opt-in)."""
        from .card_renderer import build_card

        if progress:
            progress("Offline card mode — not a live-page recording")
        from ..theme import palette

        return build_card(
            cand, analysis, out_path,
            duration=narration_duration or 40.0,
            font_file=self.cfg.font_file,
            colors=palette(self.cfg.theme, self.cfg.accent_color),
            progress=progress,
        )

    # ------------------------------------------------------------------ #
    def _drive(self, page, cand: RepoCandidate, analysis: RepoAnalysis,
               timestamps: list[dict[str, Any]],
               narration_duration: float,
               progress: Callable[[str], None] | None) -> None:
        """Scene script shared by the local and CDP backends."""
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

        # --- Scene 1: repository header (name, desc, stars) --------------
        if progress:
            progress("Showing repository header")
        page.evaluate("window.scrollTo(0, 0)")
        page.wait_for_timeout(1600)

        # --- Scene 2: README scroll with narration sync ------------------
        self._scroll_readme(
            page, analysis, timestamps,
            narration_duration, progress,
        )

        # --- Scene 3: screenshots / images in README ---------------------
        self._show_readme_images(page, progress)

        # --- Scene 4: outro with repo name + channel CTA -----------------
        if progress:
            progress("Recording outro with channel CTA")
        self._outro(page, cand, analysis)

    # ------------------------------------------------------------------ #
    def _record_local(self, cand: RepoCandidate, analysis: RepoAnalysis,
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
                self._drive(page, cand, analysis, timestamps or [],
                            narration_duration, progress)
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

    # ------------------------------------------------------------------ #
    def _record_cdp(self, cand: RepoCandidate, analysis: RepoAnalysis,
                    out_path: Path, *,
                    timestamps: list[dict[str, Any]] | None,
                    narration_duration: float,
                    progress: Callable[[str], None] | None) -> Path:
        """Record through a remote browser over the CDP protocol.

        Used on Termux (Chromium cannot run natively on Android): the
        phone drives a Chrome/Chromium instance on the LAN via
        PLAYWRIGHT_CDP_ENDPOINT and captures frames with
        Page.startScreencast — still a genuine screen recording of the
        real GitHub page. The remote browser is never closed.
        """
        from playwright.sync_api import sync_playwright

        endpoint = self.cfg.playwright_cdp_endpoint
        if not endpoint:
            raise RecorderError(
                "CAPTURE_BACKEND=cdp but PLAYWRIGHT_CDP_ENDPOINT is empty."
            )
        out_path.parent.mkdir(parents=True, exist_ok=True)
        frames: list[tuple[float, bytes]] = []

        with sync_playwright() as pw:
            try:
                browser = pw.chromium.connect_over_cdp(endpoint)
            except Exception as exc:  # noqa: BLE001
                raise RecorderError(
                    f"Cannot reach CDP endpoint {endpoint}: {exc}. "
                    "Start Chrome with --remote-debugging-port=9222 on "
                    "your PC (see docs/termux.md)."
                ) from exc
            context = (browser.contexts[0] if browser.contexts
                       else browser.new_context())
            page = context.new_page()
            page.set_default_timeout(45_000)
            cdp = context.new_cdp_session(page)
            # exact 9:16 viewport regardless of the remote window size
            cdp.send("Emulation.setDeviceMetricsOverride", {
                "width": RECORD_WIDTH,
                "height": RECORD_HEIGHT,
                "deviceScaleFactor": 1,
                "mobile": False,
            })

            def on_frame(params: dict[str, Any]) -> None:
                try:
                    frames.append(
                        (time.monotonic(),
                         base64.b64decode(params["data"]))
                    )
                    cdp.send("Page.screencastFrameAck",
                             {"sessionId": params["sessionId"]})
                except Exception:  # noqa: BLE001 - never kill the session
                    pass

            cdp.on("Page.screencastFrame", on_frame)
            cdp.send("Page.enable")
            cdp.send("Page.startScreencast", {
                "format": "jpeg",
                "quality": 85,
                "maxWidth": RECORD_WIDTH,
                "maxHeight": RECORD_HEIGHT,
                "everyNthFrame": 1,
            })
            if progress:
                progress(f"Recording via CDP endpoint {endpoint}")
            try:
                self._drive(page, cand, analysis, timestamps or [],
                            narration_duration, progress)
            finally:
                try:
                    cdp.send("Page.stopScreencast")
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.4)  # flush trailing frames
                try:
                    page.close()  # close OUR tab only, never the browser
                except Exception:  # noqa: BLE001
                    pass
            # no browser.close(): the remote browser belongs to the user

        if len(frames) < 10:
            raise RecorderError(
                f"CDP screencast captured only {len(frames)} frame(s) — "
                "the remote page may not have rendered."
            )
        return self._assemble_frames(frames, out_path, progress=progress)

    # ------------------------------------------------------------------ #
    @staticmethod
    def _assemble_frames(frames: list[tuple[float, bytes]],
                         out_path: Path, *, progress=None) -> Path:
        """Variable-timing JPEG frames -> fixed 30 fps webm (VP8)."""
        ffmpeg = find_tool("ffmpeg")
        if not ffmpeg:
            raise RecorderError("ffmpeg not found — cannot assemble frames")

        frame_dir = out_path.parent / f"frames-{int(time.time())}"
        frame_dir.mkdir(parents=True, exist_ok=True)
        try:
            lines: list[str] = []
            last_name = ""
            for i, (ts, data) in enumerate(frames):
                jpg = frame_dir / f"f{i:05d}.jpg"
                jpg.write_bytes(data)
                lines.append(f"file '{jpg}'")
                last_name = str(jpg)
                if i + 1 < len(frames):
                    gap = frames[i + 1][0] - ts
                    lines.append(f"duration {max(0.04, min(gap, 5.0)):.3f}")
            # concat spec: final file repeated without duration
            lines.append(f"file '{last_name}'")
            listing = frame_dir / "list.txt"
            listing.write_text("\n".join(lines) + "\n", encoding="utf-8")

            cmd = [
                ffmpeg, "-y", "-f", "concat", "-safe", "0",
                "-i", str(listing),
                "-vf", "fps=30,format=yuv420p",
                "-c:v", "libvpx", "-b:v", "2M",
                "-pix_fmt", "yuv420p", str(out_path),
            ]
            import subprocess
            proc = subprocess.run(cmd, capture_output=True, timeout=600)
            if proc.returncode != 0:
                tail = proc.stderr.decode("utf-8", "replace")[-400:]
                raise RecorderError(
                    f"Assembling CDP frames failed: {tail}"
                )
            if not out_path.exists() or out_path.stat().st_size < 1024:
                raise RecorderError(
                    f"Assembled recording missing/truncated: {out_path}"
                )
            if progress:
                progress(f"Recording saved: {out_path.name}")
            return out_path
        finally:
            shutil.rmtree(frame_dir, ignore_errors=True)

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
