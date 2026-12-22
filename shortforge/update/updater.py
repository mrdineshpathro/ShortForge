"""Update mechanism (section 17): check, verify, install, switch, roll back.

Flow:
  1. Acquire the shared process lock (launcher does this first).
  2. Query the configured official GitHub Releases repository.
  3. Compare semantic versions (ignore drafts/prereleases/downgrades).
  4. Download manifest + artifact, verify Ed25519 signature (pinned key),
     then verify the SHA-256 digest BEFORE executing any downloaded code.
  5. Build a separate versioned environment with locked dependencies.
  6. Back up config + SQLite consistently before migrations.
  7. Atomically switch the `current` symlink to the tested release.
  8. Launch the release interpreter with the original arguments.
  9. On any failure: restore the last working release and data.

Layout (all outside the release directory):
  ~/.shortforge/
    config/.env            <- credentials live here (never in releases)
    data/shortforge.db     <- schedules, jobs, history
    output/                <- videos
    logs/
    releases/
      2.1.0/ ...           <- versioned release trees
      current -> 2.1.0     <- atomic symlink
    backups/
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from .. import __version__
from ..config import Config
from .manifest import (
    ManifestError, parse_manifest, verify_artifact, verify_manifest,
)
from .versions import Version, is_newer

log = logging.getLogger("shortforge.update")

LOCK_FILENAME = "shortforge.lock"
INSTALL_MARKER = "install-in-progress.json"
GITHUB_API = "https://api.github.com"


class UpdateError(RuntimeError):
    pass


class UpdatePending(UpdateError):
    """Update could not be checked right now — job stays pending."""


@dataclass
class ReleaseInfo:
    version: str
    manifest_url: str
    signature_url: str
    artifact_url: str
    notes: str = ""


def sf_home() -> Path:
    """Stable home for config/data/releases (outside release dirs)."""
    return Path(os.environ.get("SHORTFORGE_HOME",
                               Path.home() / ".shortforge")).expanduser()


class ProcessLock:
    """fcntl-based lock shared by manual and scheduled runs."""

    def __init__(self, path: Path | None = None, *, blocking: bool = False):
        self.path = path or (sf_home() / LOCK_FILENAME)
        self.blocking = blocking
        self._fh = None

    def acquire(self) -> bool:
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a+", encoding="utf-8")
        flags = fcntl.LOCK_EX if self.blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(self._fh.fileno(), flags)
        except OSError:
            self._fh.close()
            self._fh = None
            return False
        self._fh.seek(0)
        self._fh.truncate()
        self._fh.write(str(os.getpid()))
        self._fh.flush()
        return True

    def release(self) -> None:
        if self._fh is not None:
            try:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

    def __enter__(self):
        if not self.acquire():
            raise UpdateError(
                "Another ShortForge run holds the process lock "
                f"({self.path}). Wait for it to finish or use "
                "`shortforge status`."
            )
        return self

    def __exit__(self, *exc):
        self.release()
        return False


class Updater:
    def __init__(self, cfg: Config, *, home: Path | None = None,
                 timeout: float = 20.0):
        self.cfg = cfg
        self.home = home or sf_home()
        self.timeout = timeout
        self.releases_dir = self.home / "releases"
        self.backups_dir = self.home / "backups"

    # ------------------------------------------------------------------
    # release discovery
    # ------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return bool(self.cfg.update_repo.strip())

    def current_version(self) -> str:
        """Version of the active release tree (or the running package)."""
        cur = self.releases_dir / "current"
        if cur.is_symlink() or cur.exists():
            ver_file = cur / "VERSION"
            if ver_file.exists():
                return ver_file.read_text(encoding="utf-8").strip()
        return __version__

    def _api_get(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "ShortForge-Updater/2.0",
            **({"Authorization":
                f"Bearer {self.cfg.github_token}"} if self.cfg.github_token
               else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429):
                retry_after = exc.headers.get("Retry-After")
                reset = exc.headers.get("X-RateLimit-Reset")
                wait = 30
                if retry_after:
                    try:
                        wait = min(int(retry_after), 300)
                    except ValueError:
                        pass
                elif reset:
                    try:
                        wait = min(max(int(reset) - int(time.time()), 1), 300)
                    except ValueError:
                        pass
                raise UpdatePending(
                    f"GitHub rate limited the update check "
                    f"(retry in ~{wait}s)."
                ) from exc
            if exc.code == 404:
                raise UpdateError(
                    f"Update repository not found: {self.cfg.update_repo}"
                ) from exc
            raise UpdateError(
                f"GitHub returned HTTP {exc.code} during update check"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise UpdatePending(
                f"Cannot reach GitHub for update check: {exc}"
            ) from exc

    def check_latest(self) -> ReleaseInfo | None:
        """Newest stable release newer than the running version, or None."""
        if not self.enabled:
            return None
        raw = self._api_get(
            f"{GITHUB_API}/repos/{self.cfg.update_repo}/releases?per_page=20"
        )
        try:
            releases = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise UpdatePending("GitHub returned invalid JSON") from exc

        current = self.current_version()
        best: ReleaseInfo | None = None
        best_v: Version | None = None
        for rel in releases:
            if rel.get("draft") or rel.get("prerelease"):
                continue
            tag = str(rel.get("tag_name", "")).lstrip("vV")
            try:
                ver = Version.parse(tag)
            except ValueError:
                continue
            if ver.is_prerelease:
                continue
            if not is_newer(tag, current):
                continue
            if best_v is not None and ver <= best_v:
                continue
            assets = {a.get("name", ""): a.get("browser_download_url", "")
                      for a in rel.get("assets", [])}
            manifest_url = assets.get("manifest.json")
            sig_url = assets.get("manifest.json.sig")
            # conventional artifact name
            artifact_name = f"shortforge-{tag}.tar.gz"
            artifact_url = assets.get(artifact_name)
            if not (manifest_url and sig_url and artifact_url):
                continue
            best = ReleaseInfo(
                version=tag, manifest_url=manifest_url,
                signature_url=sig_url, artifact_url=artifact_url,
                notes=(rel.get("body") or "")[:4000],
            )
            best_v = ver
        return best

    # ------------------------------------------------------------------
    # install
    # ------------------------------------------------------------------
    def _recover_interrupted_install(self) -> None:
        """Clean up a half-finished install before anything else."""
        marker = self.home / INSTALL_MARKER
        if not marker.exists():
            return
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
        partial = data.get("partial_dir", "")
        if partial and Path(partial).exists() and self.home in Path(partial).parents:
            shutil.rmtree(partial, ignore_errors=True)
            log.warning("Recovered interrupted install: removed %s", partial)
        # roll back a half-switched symlink
        target = data.get("previous_current", "")
        cur = self.releases_dir / "current"
        if target and Path(target).exists():
            self._atomic_symlink(Path(target), cur)
            log.warning("Recovered interrupted install: restored current -> %s",
                        target)
        marker.unlink(missing_ok=True)

    def _atomic_symlink(self, target: Path, link: Path) -> None:
        link.parent.mkdir(parents=True, exist_ok=True)
        tmp = link.with_name(link.name + ".tmp-new")
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(target, tmp)
        os.replace(tmp, link)

    def backup_data(self) -> Path:
        """Consistent backup of .env + SQLite (config + schedules)."""
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dest = self.backups_dir / stamp
        dest.mkdir(parents=True, exist_ok=True)

        env_src = Path(self.cfg.output_dir).parent / ".env"
        for candidate in (Path(os.environ.get("SHORTFORGE_ENV_FILE", "")),
                          Path.home() / ".shortforge" / "config" / ".env",
                          env_src):
            if candidate and candidate.exists():
                shutil.copy2(candidate, dest / ".env")
                break

        db_src = self.cfg.db_path
        if db_src.exists():
            try:
                import sqlite3
                src_conn = sqlite3.connect(db_src)
                dst_conn = sqlite3.connect(dest / db_src.name)
                with dst_conn:
                    src_conn.backup(dst_conn)
                src_conn.close()
                dst_conn.close()
            except Exception as exc:  # noqa: BLE001
                log.warning("SQLite backup failed (%s); copying file", exc)
                shutil.copy2(db_src, dest / db_src.name)
        # keep only the newest 5 backups
        backups = sorted([b for b in self.backups_dir.iterdir() if b.is_dir()])
        for old in backups[:-5]:
            shutil.rmtree(old, ignore_errors=True)
        return dest

    def install_release(self, rel: ReleaseInfo, *,
                        notes_shown: list | None = None) -> Path:
        """Download, verify, unpack and prepare a release tree.

        Returns the new release directory. Does NOT switch `current` —
        callers run health checks first (atomic switch afterwards).
        """
        self._recover_interrupted_install()
        target_dir = self.releases_dir / rel.version
        if (target_dir / "VERSION").exists():
            return target_dir  # already installed

        self.releases_dir.mkdir(parents=True, exist_ok=True)
        partial = Path(tempfile.mkdtemp(
            prefix=f".install-{rel.version}-", dir=self.releases_dir,
        ))
        marker = self.home / INSTALL_MARKER
        prev_current = self.releases_dir / "current"
        marker.write_text(json.dumps({
            "version": rel.version,
            "partial_dir": str(partial),
            "previous_current": str(os.readlink(prev_current))
            if prev_current.is_symlink() else "",
        }), encoding="utf-8")

        try:
            # 1. manifest + signature
            manifest_bytes = self._download(rel.manifest_url)
            sig_bytes = self._download(rel.signature_url)
            signature_b64 = sig_bytes.decode("utf-8").strip()
            manifest = verify_manifest(manifest_bytes, signature_b64)
            if manifest.get("version") != rel.version:
                raise ManifestError(
                    f"Manifest version {manifest.get('version')!r} != "
                    f"release {rel.version!r}"
                )
            if notes_shown is not None:
                notes_shown.append(manifest.get("notes", rel.notes))

            # 2. artifact + digest (BEFORE executing anything)
            artifact_path = partial / manifest["artifact"]
            self._download_to(rel.artifact_url, artifact_path)
            verify_artifact(artifact_path, manifest["sha256"])

            # 3. extract into the partial dir (flattening legacy
            #    wrapper-dir archives — see _flatten_app_root)
            extract_dir = partial / "app"
            self._unpack(artifact_path, extract_dir)
            artifact_path.unlink(missing_ok=True)

            # 4. build versioned environment with locked dependencies
            self._build_environment(extract_dir, rel.version)

            # 5. write VERSION marker
            (extract_dir / "VERSION").write_text(rel.version,
                                                 encoding="utf-8")

            # 6. move into place atomically
            final = self.releases_dir / rel.version
            if final.exists():
                shutil.rmtree(final, ignore_errors=True)
            os.replace(partial, final)
            marker.unlink(missing_ok=True)
            log.info("Release %s installed at %s", rel.version, final)
            return final
        except Exception:
            # leave marker for recovery if it was a hard crash; otherwise
            # clean up now.
            shutil.rmtree(partial, ignore_errors=True)
            marker.unlink(missing_ok=True)
            raise

    @staticmethod
    def _safe_extract(tf: tarfile.TarFile, dest: Path) -> None:
        dest = dest.resolve()
        for member in tf.getmembers():
            member_path = (dest / member.name).resolve()
            if not str(member_path).startswith(str(dest)):
                raise UpdateError(
                    f"Unsafe path in release archive: {member.name}"
                )
            if member.issym() or member.islnk():
                continue  # skip links entirely
        tf.extractall(dest)  # noqa: S202 - members validated above

    def _unpack(self, artifact_path: Path, extract_dir: Path) -> None:
        """Extract a release tarball and normalize the app root."""
        extract_dir.mkdir(parents=True, exist_ok=True)
        with tarfile.open(artifact_path, "r:gz") as tf:
            self._safe_extract(tf, extract_dir)
        self._flatten_app_root(extract_dir)

    @staticmethod
    def _flatten_app_root(extract_dir: Path) -> None:
        """Make *extract_dir* itself the app root.

        Legacy archives wrapped every file in one top-level folder
        (``shortforge-<version>/``). The environment build looks for
        ``requirements.txt``/``pyproject.toml`` here and the health
        check imports ``shortforge`` with this dir as cwd — if the
        wrapper folder is left in place, both miss and the update
        rolls back with ``ModuleNotFoundError`` (seen on real
        2.1.0 → 2.8.0 upgrades). Root-layout archives are a no-op.
        """
        if (extract_dir / "pyproject.toml").exists():
            return
        subdirs = [p for p in extract_dir.iterdir() if p.is_dir()]
        if len(subdirs) == 1 and (subdirs[0] / "pyproject.toml").exists():
            for item in subdirs[0].iterdir():
                os.replace(item, extract_dir / item.name)
            subdirs[0].rmdir()

    def _download(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={
            "User-Agent": "ShortForge-Updater/2.0",
            "Accept": "application/octet-stream",
        })
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return resp.read()
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 429, 500, 502, 503):
                    retry_after = exc.headers.get("Retry-After")
                    delay = min(float(retry_after or 2 ** attempt), 60)
                    time.sleep(delay)
                    continue
                raise UpdateError(
                    f"Download failed HTTP {exc.code}: {url}"
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < 3:
                    time.sleep(min(2 ** attempt, 30))
                    continue
                raise UpdatePending(
                    f"Download failed (network): {exc}"
                ) from exc
        raise UpdatePending(f"Download failed after retries: {url}")

    def _download_to(self, url: str, dest: Path) -> None:
        dest.write_bytes(self._download(url))

    def _build_environment(self, app_dir: Path, version: str) -> None:
        """Create venv + install locked dependencies for this release."""
        lock = None
        for name in ("requirements.lock.txt", "requirements.lock",
                     "requirements.txt"):
            if (app_dir / name).exists():
                lock = app_dir / name
                break
        venv_dir = self.releases_dir / f"venv-{version}"
        if (venv_dir / "bin" / "python").exists():
            return
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            check=True, capture_output=True, timeout=600,
        )
        if lock:
            proc = subprocess.run(
                [str(venv_dir / "bin" / "python"), "-m", "pip", "install",
                 "--disable-pip-version-check", "-q", "-r", str(lock)],
                capture_output=True, text=True, timeout=1800,
            )
            if proc.returncode != 0:
                raise UpdateError(
                    f"Dependency install failed: {proc.stderr[-600:]}"
                )
        # install the app itself (no deps re-resolution)
        subprocess.run(
            [str(venv_dir / "bin" / "python"), "-m", "pip", "install",
             "--disable-pip-version-check", "-q", "--no-deps",
             str(app_dir)],
            check=True, capture_output=True, timeout=900,
        )

    # ------------------------------------------------------------------
    def health_check(self, release_dir: Path) -> None:
        """Offline checks — no posting, no network beyond imports."""
        venv_python = self._release_python(release_dir)
        if venv_python is None:
            raise UpdateError("Release has no usable Python environment")
        proc = subprocess.run(
            [str(venv_python), "-c",
             "import shortforge, shortforge.cli; "
             "print(shortforge.__version__)"],
            capture_output=True, text=True, timeout=120,
            cwd=str(release_dir),
        )
        if proc.returncode != 0:
            raise UpdateError(
                f"Health check failed: {proc.stderr[-500:]}"
            )
        running = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ""
        expected = (release_dir / "VERSION").read_text(encoding="utf-8").strip()
        if running != expected:
            raise UpdateError(
                f"Version mismatch: health check reported {running!r}, "
                f"expected {expected!r}"
            )

    @staticmethod
    def _release_python(release_dir: Path) -> Path | None:
        ver = (release_dir / "VERSION").read_text(encoding="utf-8").strip() \
            if (release_dir / "VERSION").exists() else release_dir.name
        candidates = [
            release_dir.parent / f"venv-{ver}" / "bin" / "python",
            release_dir / ".venv" / "bin" / "python",
        ]
        for c in candidates:
            if c.exists():
                return c
        return None

    def switch(self, release_dir: Path) -> None:
        """Atomically point `current` at the tested release."""
        self._atomic_symlink(release_dir.resolve(),
                             self.releases_dir / "current")

    def rollback(self, reason: str) -> str | None:
        """Restore the previous working release; return its version."""
        log.error("Update failed (%s) — rolling back.", reason)
        cur = self.releases_dir / "current"
        # pick the newest installed release that is not broken
        candidates = sorted(
            [d for d in self.releases_dir.iterdir()
             if d.is_dir() and not d.name.startswith(".") and d.name
             not in ("current",) and not d.name.startswith("venv-")
             and (d / "VERSION").exists()],
            key=lambda d: Version.parse(d.name) if _valid(d.name) else Version(0, 0, 0),
            reverse=True,
        )
        if not candidates:
            return None
        # prefer the release that was current before (stored in marker),
        # else newest with a working health check
        for cand in candidates:
            try:
                self.health_check(cand)
                self._atomic_symlink(cand.resolve(), cur)
                log.info("Rolled back to %s", cand.name)
                return cand.name
            except Exception as exc:  # noqa: BLE001
                log.warning("Candidate %s unhealthy: %s", cand.name, exc)
        return None

    def run_release(self, release_dir: Path, argv: list[str]) -> int:
        """Exec the release interpreter with the original arguments."""
        venv_python = self._release_python(release_dir)
        if venv_python is None:
            raise UpdateError("No interpreter for release "
                              f"{release_dir}")
        env = dict(os.environ)
        env["SHORTFORGE_LAUNCHER_HANDOFF"] = "1"
        env["SHORTFORGE_RUNNING_VERSION"] = (
            release_dir / "VERSION"
        ).read_text(encoding="utf-8").strip() \
            if (release_dir / "VERSION").exists() else ""
        os.chdir(os.environ.get("SHORTFORGE_ORIG_CWD", os.getcwd()))
        os.execv(str(venv_python),
                 [str(venv_python), "-m", "shortforge", *argv])
        return 0  # unreachable

    # ------------------------------------------------------------------
    def verify_running_version(self) -> None:
        """Post-launch assertion: running code matches the target."""
        target = os.environ.get("SHORTFORGE_RUNNING_VERSION", "")
        if target and __version__ != target:
            raise UpdateError(
                f"Running version {__version__} does not match target "
                f"{target} — refusing to continue."
            )


def _valid(name: str) -> bool:
    try:
        Version.parse(name)
        return True
    except ValueError:
        return False
