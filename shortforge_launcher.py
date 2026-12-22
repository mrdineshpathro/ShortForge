#!/usr/bin/env python3
"""ShortForge stable launcher — update-before-start (section 17).

This file lives OUTSIDE the versioned application and its virtual
environment. Every job entry point goes through it:

    shortforge run (asks how many videos), generate, retry-failed,
    resend, and the legacy `.venv/bin/python short.py --send`.

Flow:
  1. acquire the shared process lock;
  2. recover any interrupted installation (before loading app modules);
  3. check the configured official GitHub Releases source;
  4. compare semantic versions (drafts/prereleases/downgrades ignored);
  5. if newer: verify the signed manifest with the pinned key, check the
     artifact digest, install into a versioned environment, back up
     config + SQLite, health-check offline, atomically switch, then
     launch the release interpreter with the ORIGINAL arguments;
  6. single-use handoff (env flag) prevents update loops;
  7. offline commands (help, version, status, logs, stop, doctor) never
     require the update service;
  8. failures roll back to the last working release and leave the job
     PENDING (exit 75) for later retry — never silently outdated.

Stdlib only: this file must run before any application environment
exists. Application modules are imported AFTER recovery, and only for
verification (which fails safe).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

EXIT_PENDING = 75          # EX_TEMPFAIL — job stays pending
EXIT_UPDATE_LOOP = 76      # handoff guard tripped

LAUNCHER_DIR = Path(__file__).resolve().parent
HANDOFF_ENV = "SHORTFORGE_LAUNCHER_HANDOFF"
PENDING_MARKER = "pending-job.json"

# Commands that must work offline, without the update service.
# `watchdog` must stay offline: it probes the very process lock the
# launcher would otherwise take (deadlock if it were a job command).
OFFLINE_COMMANDS = {
    "help", "-h", "--help", "version", "--version", "-V",
    "status", "logs", "stop", "doctor", "watchdog", "stats",
}

# Commands that start real work (must pass the update check first).
JOB_COMMANDS = {
    "run", "generate", "retry-failed", "resend", "start", "send",
    "setup", "search", "test-telegram", "test-ollama", "test-voice",
    "schedule", "history", "clean", "update",
}


def _classify(argv: list[str]) -> tuple[str, bool]:
    """Return (command, is_job_command)."""
    for arg in argv:
        if arg.startswith("-"):
            continue
        if arg in OFFLINE_COMMANDS:
            return arg, False
        if arg in JOB_COMMANDS:
            return arg, True
        # unknown subcommand: treat as job to be safe
        return arg, True
    # bare invocation -> help
    return "help", False


def _sf_home() -> Path:
    return Path(os.environ.get("SHORTFORGE_HOME",
                               Path.home() / ".shortforge")).expanduser()


def _print_help() -> int:
    """Launcher help — fully offline (section 17.7)."""
    print(
        "ShortForge Launcher (update-before-start)\n"
        "\n"
        "Usage: shortforge <command> [args]\n"
        "\n"
        "This stable launcher runs BEFORE the versioned app: it takes the\n"
        "shared process lock, verifies signed releases, and switches\n"
        "atomically with rollback. Every job entry point goes through it:\n"
        "  shortforge run (asks how many videos) | generate | retry-failed | resend\n"
        "  (background auto-run was removed — use `shortforge run`)\n"
        "\n"
        "Offline commands (never need the update service):\n"
        "  help      show this help\n"
        "  version   show launcher and application versions\n"
        "  status    show today's progress\n"
        "  logs      show app logs\n"
        "  stop      stop any leftover legacy service\n"
        "  doctor    run local health checks\n"
        "\n"
        "Job commands (update check runs first, then the app):\n"
        "  setup, search, generate, run (ask for N videos),\n"
        "  retry-failed, resend,\n"
        "  history, schedule, clean, update [--check],\n"
        "  test-telegram, test-voice, test-ollama\n"
        "\n"
        "Exit codes: 0 ok, 75 job pending (update/lock unavailable),\n"
        "            76 update-loop guard, 10 update available (--check).\n"
        "\n"
        "Developer: Dinesh Pathro — github.com/mrdineshpathro"
    )
    return 0


def _print_version() -> int:
    """Launcher + app version — offline (section 17.7)."""
    app_version = "unknown"
    pkg_init = LAUNCHER_DIR / "shortforge" / "__init__.py"
    if pkg_init.exists():
        import re
        m = re.search(r'__version__\s*=\s*"([^"]+)"',
                      pkg_init.read_text(encoding="utf-8"))
        if m:
            app_version = m.group(1)
    release_dir, _ = _current_app()
    release_version = "none"
    if release_dir and (release_dir / "VERSION").exists():
        release_version = (release_dir / "VERSION").read_text(
            encoding="utf-8").strip()
    print("ShortForge launcher: 2.8.0 (stable, update-before-start)")
    print(f"app: {app_version} (checkout at {LAUNCHER_DIR})")
    print(f"active release: {release_version}")
    return 0


def _acquire_lock(home: Path, *, blocking: bool):
    """Shared fcntl lock; cleared FD_CLOEXEC so it survives exec."""
    import fcntl
    import stat as statmod

    lock_path = home / "shortforge.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        fcntl.flock(fh.fileno(), flags)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    # keep the lock across exec into the release interpreter
    try:
        import fcntl as _f
        fd_flags = _f.fcntl(fh.fileno(), _f.F_GETFD)
        _f.fcntl(fh.fileno(), _f.F_SETFD, fd_flags & ~_f.FD_CLOEXEC)
    except (ImportError, OSError):
        pass
    return fh


def _recover_interrupted_install(home: Path) -> None:
    """Stdlib-only recovery BEFORE loading any app module."""
    import shutil

    marker = home / "install-in-progress.json"
    if not marker.exists():
        return
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except ValueError:
        data = {}
    partial = data.get("partial_dir", "")
    if partial:
        p = Path(partial)
        try:
            if p.exists() and home.resolve() in p.resolve().parents:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass
    prev = data.get("previous_current", "")
    if prev:
        target = Path(prev)
        cur = home / "releases" / "current"
        if target.exists():
            tmp = cur.with_name(cur.name + ".tmp-new")
            try:
                if tmp.is_symlink() or tmp.exists():
                    tmp.unlink()
                os.symlink(target, tmp)
                os.replace(tmp, cur)
            except OSError:
                pass
    try:
        marker.unlink()
    except OSError:
        pass


def _load_update_module():
    """Import the update stack from the repo/release checkout.

    Recovery has already happened at this point (section 17.1).
    """
    if str(LAUNCHER_DIR) not in sys.path:
        sys.path.insert(0, str(LAUNCHER_DIR))
    from shortforge.config import load_config          # noqa: PLC0415
    from shortforge.update import Updater, UpdateError, UpdatePending  # noqa: PLC0415
    from shortforge.update.updater import ProcessLock   # noqa: PLC0415
    return load_config, Updater, UpdateError, UpdatePending, ProcessLock


def _mark_pending(home: Path, argv: list[str], reason: str) -> None:
    try:
        (home / PENDING_MARKER).write_text(json.dumps({
            "argv": argv,
            "reason": reason,
            "since": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }), encoding="utf-8")
    except OSError:
        pass


def _clear_pending(home: Path) -> None:
    try:
        (home / PENDING_MARKER).unlink()
    except OSError:
        pass


def _clear_pending_if_same(home: Path, argv: list[str]) -> None:
    """Drop the marker when the job that previously pended now succeeded."""
    marker = home / PENDING_MARKER
    if not marker.exists():
        return
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return
    if data.get("argv") == argv:
        _clear_pending(home)


def _current_app() -> tuple[Path | None, Path | None]:
    """Resolve (release_dir, python) for the active release, if any."""
    home = _sf_home()
    cur = home / "releases" / "current"
    if cur.is_symlink() or cur.exists():
        try:
            target = cur.resolve()
            if (target / "VERSION").exists():
                ver = (target / "VERSION").read_text(encoding="utf-8").strip()
                venv_py = home / "releases" / f"venv-{ver}" / "bin" / "python"
                if venv_py.exists():
                    return target, venv_py
        except OSError:
            pass
    return None, None


def _run_in_place(argv: list[str]) -> int:
    """Run the local checkout (dev mode / no release installed)."""
    env = dict(os.environ)
    env[HANDOFF_ENV] = "1"
    # Prefer the project venv if present.
    venv_py = LAUNCHER_DIR / ".venv" / "bin" / "python"
    py = str(venv_py) if venv_py.exists() else sys.executable
    code = subprocess.call(
        [py, "-m", "shortforge", *argv],
        cwd=str(os.environ.get("SHORTFORGE_ORIG_CWD", str(LAUNCHER_DIR))),
        env=env,
    )
    if code == 0:
        _clear_pending_if_same(_sf_home(), argv)
    return code


def _exec_release(release_dir: Path, python: Path, argv: list[str]) -> int:
    env = dict(os.environ)
    env[HANDOFF_ENV] = "1"
    env["SHORTFORGE_RUNNING_VERSION"] = (
        release_dir / "VERSION"
    ).read_text(encoding="utf-8").strip()
    env["SHORTFORGE_ORIG_CWD"] = os.environ.get(
        "SHORTFORGE_ORIG_CWD", os.getcwd()
    )
    os.chdir(env["SHORTFORGE_ORIG_CWD"])
    try:
        os.execv(str(python),
                 [str(python), "-m", "shortforge", *argv])
    except OSError as exc:
        print(f"shortforge: cannot launch release: {exc}", file=sys.stderr)
        return EXIT_PENDING
    return 0  # unreachable


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command, is_job = _classify(argv)
    home = _sf_home()

    # --- 0a. launcher-native offline help/version ---------------------
    # These belong to the stable launcher itself and must work even when
    # the application environment is broken or absent (section 17.7).
    if argv and argv[0] in ("help", "-h", "--help"):
        return _print_help()
    if argv and argv[0] in ("version", "-V"):
        return _print_version()
    if argv and argv[0] == "--version":
        # honour the CLI's version format when possible, else launcher's
        try:
            from shortforge.cli import main as cli_main  # noqa: PLC0415
            return cli_main(argv)
        except Exception:  # noqa: BLE001
            return _print_version()
    if not argv:
        # bare invocation: launcher help (points at the CLI)
        return _print_help()

    # --- 0. handoff guard: we ARE the launched release ---------------
    if os.environ.get(HANDOFF_ENV) == "1" and "--launcher-check" not in argv:
        # The release interpreter reached the launcher again (should not
        # happen); run the app directly to avoid an update loop.
        from shortforge.cli import main as cli_main  # noqa: PLC0415
        return cli_main(argv)

    # `shortforge update --check` only reports availability.
    update_check_only = (command == "update" and "--check" in argv)

    # --- 1. process lock ---------------------------------------------
    lock_fh = None
    if is_job and not update_check_only:
        lock_fh = _acquire_lock(home, blocking=False)
        if lock_fh is None:
            print(
                "shortforge: another run is active (process lock held). "
                "Use `shortforge status` to inspect it.",
                file=sys.stderr,
            )
            return EXIT_PENDING

    try:
        # --- 2. recover interrupted installation (stdlib first) -------
        _recover_interrupted_install(home)

        # --- 3-4. update check ---------------------------------------
        try:
            (load_config, Updater, UpdateError, UpdatePending,
             _ProcessLock) = _load_update_module()
            cfg = load_config()
            updater = Updater(cfg, home=home)
        except Exception as exc:  # noqa: BLE001 - app modules unusable
            # The launcher's own interpreter (system python3 behind a
            # bare shebang) may lack the application's third-party deps
            # even though the project venv has them — the classic
            # "No module named 'dotenv'" on first run. Run the app via
            # the venv instead of blocking the job. Hosted entry points
            # (shim, systemd) run the launcher UNDER the venv, so the
            # full update-before-start check still applies there.
            venv_py = LAUNCHER_DIR / ".venv" / "bin" / "python"
            if venv_py.exists():
                if is_job and not update_check_only:
                    print(
                        f"shortforge: launcher environment incomplete "
                        f"({exc}); running via .venv "
                        "(update check skipped this run).",
                        file=sys.stderr,
                    )
                return _run_in_place(argv)
            if is_job:
                _mark_pending(home, argv, f"cannot load app: {exc}")
                print(
                    f"shortforge: cannot load application ({exc}); "
                    "job left pending.\n"
                    "  Fix: run ./install.sh to create .venv and "
                    "install dependencies, then retry.",
                    file=sys.stderr,
                )
                return EXIT_PENDING
            # offline commands fall back to in-place execution
            return _run_in_place(argv)

        if not updater.enabled:
            # Updates disabled (dev mode): run in place immediately.
            if update_check_only:
                print("Updates disabled (SHORTFORGE_UPDATE_REPO empty).")
                return 0
            return _run_in_place(argv)

        # Single-use handoff: a job already passed this check in the
        # same invocation (scheduled batches re-enter explicitly).
        if os.environ.get("SHORTFORGE_UPDATE_CHECKED") == "1" \
                and is_job and command != "update":
            release_dir, py = _current_app()
            if release_dir and py:
                return _exec_release(release_dir, py, argv)
            return _run_in_place(argv)

        release = None
        attempts = 0
        while attempts < 3:
            attempts += 1
            try:
                release = updater.check_latest()
                break
            except UpdatePending as exc:
                if attempts < 3:
                    time.sleep(min(2 ** attempts * 5, 60))
                    continue
                if is_job and not update_check_only:
                    _mark_pending(home, argv, str(exc))
                    print(
                        f"shortforge: update check unavailable ({exc}); "
                        "job left pending and will retry later.",
                        file=sys.stderr,
                    )
                    # Lock is released by the finally block below —
                    # never close it here (double release => flock on a
                    # closed file handle).
                    return EXIT_PENDING
                # offline command: run what we have
                print(f"shortforge: update check unavailable ({exc})",
                      file=sys.stderr)
                return _run_in_place(argv)
            except Exception as exc:  # noqa: BLE001
                if is_job and not update_check_only:
                    _mark_pending(home, argv, str(exc))
                    print(
                        f"shortforge: update check failed ({exc}); "
                        "job left pending.",
                        file=sys.stderr,
                    )
                    return EXIT_PENDING
                print(f"shortforge: update check failed ({exc})",
                      file=sys.stderr)
                return _run_in_place(argv)

        if release is None:
            # Current — start the original job immediately.
            if update_check_only:
                print(f"ShortForge is up to date "
                      f"(running {updater.current_version()}).")
                return 0
            release_dir, py = _current_app()
            if release_dir and py:
                os.environ["SHORTFORGE_UPDATE_CHECKED"] = "1"
                return _exec_release(release_dir, py, argv)
            os.environ["SHORTFORGE_UPDATE_CHECKED"] = "1"
            return _run_in_place(argv)

        # --- 5. newer stable release exists ---------------------------
        if update_check_only:
            print(f"Update available: {release.version} "
                  f"(current {updater.current_version()}).")
            print("--- release notes ---")
            print(release.notes or "(none)")
            return 10  # distinct code: update available, NOT installed

        print(f"ShortForge update: {updater.current_version()} -> "
              f"{release.version}")
        if release.notes:
            print("--- release notes ---")
            print(release.notes)
            print("---------------------")

        notes: list = []
        try:
            new_dir = updater.install_release(release, notes_shown=notes)
            updater.health_check(new_dir)          # offline, no posting
            updater.backup_data()                  # config + SQLite
            updater.switch(new_dir)                # atomic
            # verify the running version after switch
            installed = (new_dir / "VERSION").read_text(encoding="utf-8")
            if installed.strip() != release.version:
                raise UpdateError("installed VERSION mismatch")
        except Exception as exc:  # noqa: BLE001
            rolled = updater.rollback(str(exc))
            _mark_pending(home, argv, f"install failed: {exc}")
            print(
                f"shortforge: update to {release.version} failed "
                f"({exc}); rolled back to {rolled or 'previous'}; "
                "job left pending.",
                file=sys.stderr,
            )
            return EXIT_PENDING

        _clear_pending(home)
        # --- 6. single-use handoff: run the job exactly once ----------
        release_dir, py = _current_app()
        if not release_dir or not py:
            _mark_pending(home, argv, "post-switch resolution failed")
            return EXIT_PENDING
        return _exec_release(release_dir, py, argv)

    finally:
        # Lock fd survives exec (CLOEXEC cleared); when we return here
        # we are still the launcher, so release it.
        if lock_fh is not None:
            try:
                import fcntl
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                lock_fh.close()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
