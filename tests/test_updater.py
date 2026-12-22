"""Update mechanism tests (section 17): ed25519, signed manifest,
version comparison, process lock, and launcher offline commands.

The release signing keypair is generated per-test; nothing depends on the
production secret.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from shortforge.update import ed25519
from shortforge.update.manifest import (
    ManifestError, PINNED_PUBLIC_KEY_B64, parse_manifest, sha256_file,
    verify_artifact, verify_manifest,
)
from shortforge.update.updater import (
    ProcessLock, ReleaseInfo, UpdateError, Updater,
)
from shortforge.update.versions import Version, is_newer

ROOT = Path(__file__).resolve().parents[1]
LAUNCHER = ROOT / "shortforge_launcher.py"


# ---------------------------------------------------------------------------
# ed25519 (RFC 8032 vectors + roundtrip)
# ---------------------------------------------------------------------------
def test_rfc8032_vector_1():
    sec = bytes.fromhex(
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pub = bytes.fromhex(
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    msg = b""
    sig = ed25519.sign(sec, msg)
    assert sig.hex() == (
        "e5564300c360ac729086e2cc806e828a"
        "84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46b"
        "d25bf5f0595bbe24655141438e7a100b")
    assert ed25519.verify(pub, msg, sig)
    assert ed25519.public_key(sec) == pub


def test_rfc8032_vector_2():
    sec = bytes.fromhex(
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")
    pub = bytes.fromhex(
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c")
    msg = bytes.fromhex("72")
    sig = ed25519.sign(sec, msg)
    assert sig.hex() == (
        "92a009a9f0d4cab8720e820b5f642540"
        "a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c"
        "387b2eaeb4302aeeb00d291612bb0c00")
    assert ed25519.verify(pub, msg, sig)


def test_keypair_and_signature_roundtrip():
    sec = ed25519.generate_secret()
    pub = ed25519.public_key(sec)
    msg = b"ShortForge release payload"
    sig = ed25519.sign(sec, msg)
    assert ed25519.verify(pub, msg, sig)
    # tampered message fails
    assert not ed25519.verify(pub, msg + b"x", sig)
    # tampered signature fails
    bad = bytearray(sig)
    bad[0] ^= 0xFF
    assert not ed25519.verify(pub, msg, bytes(bad))
    # wrong key fails
    other = ed25519.public_key(ed25519.generate_secret())
    assert not ed25519.verify(other, msg, sig)


def test_keypair_b64_helpers():
    sec_b64, pub_b64 = ed25519.keypair_b64()
    sec = base64.b64decode(sec_b64)
    pub = base64.b64decode(pub_b64)
    assert ed25519.public_key(sec) == pub
    sig = ed25519.sign(sec, b"x")
    assert ed25519.verify(pub, b"x", sig)


def test_verify_rejects_bad_lengths():
    assert ed25519.verify(b"short", b"m", b"s" * 64) is False
    assert ed25519.verify(b"p" * 32, b"m", b"short") is False


# ---------------------------------------------------------------------------
# signed manifest verification (real format: JSON + detached signature)
# ---------------------------------------------------------------------------
def make_manifest(version="2.1.0", artifact="shortforge-2.1.0.tar.gz",
                  digest=None):
    return json.dumps({
        "version": version,
        "artifact": artifact,
        "sha256": digest or ("ab" * 32),
        "created_at": "2026-12-20T00:00:00Z",
        "notes": "test notes",
    }, indent=2, sort_keys=True).encode("utf-8")


def sign_manifest(manifest_bytes: bytes, secret: bytes) -> str:
    sig = ed25519.sign(secret, manifest_bytes)
    return base64.b64encode(sig).decode()


def test_parse_manifest_requires_keys():
    with pytest.raises(ManifestError, match="version"):
        parse_manifest(b'{"artifact": "a", "sha256": "x"}')
    with pytest.raises(ManifestError, match="artifact"):
        parse_manifest(b'{"version": "1", "sha256": "x"}')
    with pytest.raises(ManifestError, match="sha256"):
        parse_manifest(b'{"version": "1", "artifact": "a"}')
    with pytest.raises(ManifestError, match="JSON"):
        parse_manifest(b"not json at all")


def test_verify_manifest_accepts_good_signature():
    sec = ed25519.generate_secret()
    pub = base64.b64encode(ed25519.public_key(sec)).decode()
    mb = make_manifest()
    parsed = verify_manifest(mb, sign_manifest(mb, sec),
                             public_key_b64=pub)
    assert parsed["version"] == "2.1.0"
    assert parsed["artifact"] == "shortforge-2.1.0.tar.gz"


def test_verify_manifest_rejects_wrong_key():
    sec = ed25519.generate_secret()
    other = base64.b64encode(ed25519.public_key(
        ed25519.generate_secret())).decode()
    mb = make_manifest()
    with pytest.raises(ManifestError, match="FAILED"):
        verify_manifest(mb, sign_manifest(mb, sec),
                        public_key_b64=other)


def test_verify_manifest_rejects_tampered_bytes():
    sec = ed25519.generate_secret()
    pub = base64.b64encode(ed25519.public_key(sec)).decode()
    mb = make_manifest()
    sig = sign_manifest(mb, sec)
    tampered = mb.replace(b"2.1.0", b"9.9.9")
    with pytest.raises(ManifestError, match="FAILED"):
        verify_manifest(tampered, sig, public_key_b64=pub)


def test_verify_manifest_rejects_garbage_signature():
    sec = ed25519.generate_secret()
    pub = base64.b64encode(ed25519.public_key(sec)).decode()
    with pytest.raises(ManifestError, match="base64"):
        verify_manifest(make_manifest(), "!!!not-base64!!!",
                        public_key_b64=pub)


def test_pinned_key_is_valid_base64_32_bytes():
    raw = base64.b64decode(PINNED_PUBLIC_KEY_B64)
    assert len(raw) == 32


def test_verify_artifact_digest(tmp_path):
    f = tmp_path / "a.tar.gz"
    f.write_bytes(b"payload")
    good = sha256_file(f)
    verify_artifact(f, good)          # matching digest: no raise
    verify_artifact(f, good.upper())  # case-insensitive
    with pytest.raises(ManifestError, match="mismatch"):
        verify_artifact(f, "0" * 64)


def test_sha256_file_is_chunked_digest(tmp_path):
    import hashlib
    f = tmp_path / "big.bin"
    data = b"x" * (3 * 1024 * 1024 + 17)
    f.write_bytes(data)
    assert sha256_file(f) == hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# version comparison
# ---------------------------------------------------------------------------
def test_release_versions_are_ordered():
    assert is_newer("2.1.0", "2.0.0")
    assert is_newer("2.0.1", "2.0.0")
    assert not is_newer("2.0.0", "2.0.0")
    assert not is_newer("1.9.9", "2.0.0")
    assert is_newer("10.0.0", "9.9.9")
    assert is_newer("v2.1.0", "2.0.0")


def test_prereleases_never_update():
    assert not is_newer("2.1.0-beta1", "2.0.0")
    assert not is_newer("2.1.0-rc1", "2.1.0")
    # stable beats prerelease baseline
    assert is_newer("2.1.0", "2.0.0-rc1")


def test_invalid_versions_are_ignored():
    assert not is_newer("not-a-version", "2.0.0")
    assert not is_newer("2.0.0", "garbage")
    with pytest.raises(ValueError):
        Version.parse("nope")


def test_version_parse_and_str():
    v = Version.parse("v2.3.4-beta.1")
    assert (v.major, v.minor, v.patch) == (2, 3, 4)
    assert v.is_prerelease
    assert str(v) == "2.3.4-beta.1"
    assert not Version.parse("2.3.4").is_prerelease


# ---------------------------------------------------------------------------
# process lock (shared by launcher and CLI)
# ---------------------------------------------------------------------------
def test_process_lock_exclusive(tmp_path):
    lock_path = tmp_path / "shortforge.lock"
    l1 = ProcessLock(lock_path)
    assert l1.acquire() is True
    l2 = ProcessLock(lock_path)
    assert l2.acquire() is False, "second acquire must fail"
    l1.release()
    assert l2.acquire() is True
    l2.release()


def test_process_lock_context_manager(tmp_path):
    lock_path = tmp_path / "l.lock"
    with ProcessLock(lock_path):
        other = ProcessLock(lock_path)
        assert other.acquire() is False
    assert other.acquire() is True
    other.release()


def test_process_lock_contention_raises(tmp_path):
    lock_path = tmp_path / "l2.lock"
    holder = ProcessLock(lock_path)
    assert holder.acquire()
    with pytest.raises(UpdateError, match="lock"):
        with ProcessLock(lock_path):
            pass
    holder.release()


def test_release_info_is_a_dataclass():
    rel = ReleaseInfo(version="2.1.0", manifest_url="m",
                      signature_url="s", artifact_url="a", notes="n")
    assert rel.version == "2.1.0"
    assert rel.notes == "n"


# ---------------------------------------------------------------------------
# launcher offline commands (section 17.7)
# ---------------------------------------------------------------------------
def run_launcher(*args, env_extra=None):
    env = dict(**{k: v for k, v in __import__("os").environ.items()})
    env["SHORTFORGE_HOME"] = str(Path(__file__).parent / "_launcher_home")
    # Offline-deterministic: never let these tests hit the real update
    # check (CI runners share GitHub API quotas — a rate limit would
    # add backoff sleeps and turn offline assertions into flakes).
    env.setdefault("SHORTFORGE_UPDATE_REPO", "")
    if env_extra:
        env.update(env_extra)
    return subprocess.run([sys.executable, str(LAUNCHER), *args],
                          capture_output=True, text=True, timeout=60,
                          env=env)


def test_launcher_help_is_offline_and_clear():
    proc = run_launcher("help")
    assert proc.returncode == 0
    assert "ShortForge Launcher" in proc.stdout
    assert "update-before-start" in proc.stdout
    assert "Offline commands" in proc.stdout
    assert "github.com/mrdineshpathro" in proc.stdout


def test_launcher_help_flag_also_works():
    proc = run_launcher("--help")
    assert proc.returncode == 0
    assert "ShortForge Launcher" in proc.stdout


def test_launcher_version_offline():
    proc = run_launcher("version")
    assert proc.returncode == 0
    assert "launcher:" in proc.stdout
    assert "app:" in proc.stdout
    # reads the checkout's real version (follows __version__)
    from shortforge import __version__
    assert f"app: {__version__}" in proc.stdout


def test_launcher_rejects_unknown_command():
    proc = run_launcher("frobnicate")
    assert proc.returncode != 0
    assert "invalid choice" in proc.stderr


def test_launcher_handoff_guard_runs_cli():
    """With the handoff env set, launcher must not loop on updates."""
    proc = run_launcher("history", env_extra={
        "SHORTFORGE_LAUNCHER_HANDOFF": "1",
        "SHORTFORGE_UPDATE_CHECKED": "1",
    })
    # history runs the CLI (may fail on missing env, but not exit 76)
    assert proc.returncode != 76


def test_launcher_bare_invocation_shows_help():
    proc = run_launcher()
    assert proc.returncode == 0
    assert "ShortForge Launcher" in proc.stdout


# ---------------------------------------------------------------------------
# launcher must survive an interpreter WITHOUT the app's dependencies
# (system python3 behind a bare shebang — the "No module named 'dotenv'"
# failure mode reported on first run)
# ---------------------------------------------------------------------------
def _make_bare_python(tmp_path: Path) -> Path:
    """Stdlib-only interpreter: no third-party packages visible."""
    venv = tmp_path / "bare-venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)],
        check=True, capture_output=True, timeout=120,
    )
    return venv / "bin" / "python"


def _bare_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["HOME"] = str(tmp_path / "home-user")
    env["SHORTFORGE_HOME"] = str(tmp_path / "home")
    env["SHORTFORGE_ENV_FILE"] = str(tmp_path / "no.env")
    # never inherit launcher/update state from the test runner
    for var in ("SHORTFORGE_LAUNCHER_HANDOFF", "SHORTFORGE_UPDATE_CHECKED",
                "SHORTFORGE_ORIG_CWD", "SHORTFORGE_RUNNING_VERSION",
                "SHORTFORGE_UPDATE_REPO", "PYTHONPATH"):
        env.pop(var, None)
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home-user").mkdir(exist_ok=True)
    return env


def test_launcher_falls_back_to_project_venv(tmp_path):
    """Bare interpreter + project .venv => job runs via venv, not pended.

    Self-contained: builds an isolated checkout with its own `.venv`
    (interpreter symlinked to this test's python, which has the app
    deps) so the test does not depend on CI layout.
    """
    bare = _make_bare_python(tmp_path)
    # sanity: the bare interpreter really cannot see app dependencies
    probe = subprocess.run([str(bare), "-c", "import dotenv"],
                           capture_output=True)
    assert probe.returncode != 0, "bare venv must not see site-packages"

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    shutil.copy(LAUNCHER, checkout / "shortforge_launcher.py")
    shutil.copytree(ROOT / "shortforge", checkout / "shortforge",
                    ignore=shutil.ignore_patterns("__pycache__",
                                                  "*.pyc"))
    venv_bin = checkout / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    # Wrapper, not a symlink: a bare `bin/python` symlink would miss
    # pyvenv.cfg and silently degrade to system python. The wrapper
    # execs this test's interpreter (which has the app deps) with the
    # child's cwd providing the checkout package.
    py = venv_bin / "python"
    py.write_text(
        "#!/bin/sh\n"
        f"exec '{sys.executable}' \"$@\"\n",
        encoding="utf-8",
    )
    py.chmod(0o755)

    proc = subprocess.run(
        [str(bare), str(checkout / "shortforge_launcher.py"), "clean"],
        capture_output=True, text=True, timeout=120,
        env=_bare_env(tmp_path), cwd=str(checkout),
    )
    assert proc.returncode != 75, (
        f"job must not be pended when .venv exists:\n{proc.stderr}")
    assert "running via .venv" in proc.stderr, proc.stderr
    assert not (tmp_path / "home" / "pending-job.json").exists()
    # and the command itself succeeded through the venv
    assert proc.returncode == 0, proc.stderr


def test_launcher_pends_with_install_hint_when_no_venv(tmp_path):
    """No project venv + bare interpreter => pending + actionable hint."""
    isolated = tmp_path / "checkout"
    isolated.mkdir()
    shutil.copy(LAUNCHER, isolated / "shortforge_launcher.py")
    bare = _make_bare_python(tmp_path)

    proc = subprocess.run(
        [str(bare), str(isolated / "shortforge_launcher.py"), "clean"],
        capture_output=True, text=True, timeout=120,
        env=_bare_env(tmp_path), cwd=str(isolated),
    )
    assert proc.returncode == 75, proc.stderr
    assert "install.sh" in proc.stderr, proc.stderr
    assert (tmp_path / "home" / "pending-job.json").exists()


def test_sign_and_verify_work_without_app_dependencies(tmp_path):
    """CI's sign/verify steps run on a bare interpreter: the update
    package's crypto/manifest layer must never import shortforge.config
    (python-dotenv) — regression for release run 50633971276."""
    bare = _make_bare_python(tmp_path)
    # sanity: bare interpreter cannot see app dependencies
    probe = subprocess.run([str(bare), "-c", "import dotenv"],
                           capture_output=True)
    assert probe.returncode != 0

    from shortforge.update import ed25519
    secret_b64, pub_b64 = ed25519.keypair_b64()

    artifact = tmp_path / "shortforge-9.9.9.tar.gz"
    artifact.write_bytes(b"dummy release artifact")
    out = tmp_path / "dist"
    env = _bare_env(tmp_path)
    env["SHORTFORGE_RELEASE_SIGNING_KEY"] = secret_b64
    env["SHORTFORGE_RELEASE_PUBLIC_KEY"] = pub_b64

    sign = subprocess.run(
        [str(bare), str(ROOT / "tools" / "sign_release.py"),
         str(artifact), "--version", "9.9.9", "--out", str(out)],
        capture_output=True, text=True, timeout=60,
        env=env, cwd=str(ROOT),
    )
    assert sign.returncode == 0, sign.stderr
    assert (out / "manifest.json").is_file()
    assert (out / "manifest.json.sig").is_file()

    verify = subprocess.run(
        [str(bare), str(ROOT / "tools" / "sign_release.py"),
         str(artifact), "--version", "9.9.9", "--verify",
         "--out", str(out)],
        capture_output=True, text=True, timeout=60,
        env=env, cwd=str(ROOT),
    )
    assert verify.returncode == 0, verify.stderr
    assert "OK" in verify.stdout


# ---------------------------------------------------------------------------
# E2E release layout: unpack -> env build -> health check
#
# Regression: real 2.1.0 -> 2.8.0 in-place updates rolled back with
# ModuleNotFoundError because the release tarball wrapped files in a
# shortforge-<version>/ folder while the updater treats the extract
# dir as the app root. Both archive layouts must now install cleanly.
# ---------------------------------------------------------------------------
def _make_release_tarball(tmp_path: Path, version: str, *,
                          wrapper: bool) -> Path:
    import tarfile

    stage = tmp_path / "stage"
    app = stage / f"shortforge-{version}" if wrapper else stage
    (app / "shortforge").mkdir(parents=True)
    (app / "shortforge" / "__init__.py").write_text(
        f'__version__ = "{version}"\n', encoding="utf-8")
    (app / "shortforge" / "cli.py").write_text(
        "def main():\n    return 0\n", encoding="utf-8")
    (app / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools"]\n'
        'build-backend = "setuptools.build_meta"\n'
        "\n"
        "[project]\n"
        'name = "shortforge"\n'
        f'version = "{version}"\n'
        'requires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    (app / "requirements.txt").write_text("# no deps\n", encoding="utf-8")
    (app / "VERSION").write_text(version, encoding="utf-8")
    out = tmp_path / f"shortforge-{version}.tar.gz"
    with tarfile.open(out, "w:gz") as tf:
        if wrapper:
            tf.add(app, arcname=f"shortforge-{version}")
        else:
            for p in sorted(app.iterdir()):
                tf.add(p, arcname=p.name)
    return out


@pytest.mark.parametrize("wrapper", [False, True],
                         ids=["root-layout", "wrapper-layout"])
def test_release_pipeline_accepts_both_tarball_layouts(
        tmp_home, tmp_path, wrapper):
    """unpack + env build + health check must pass for BOTH layouts."""
    from shortforge.config import load_config

    version = "9.9.9"
    tarball = _make_release_tarball(tmp_path, version, wrapper=wrapper)
    cfg = load_config()
    upd = Updater(cfg)

    # mirror production: release dir lives directly under releases_dir
    # (health check resolves venv-<version> from the parent directory)
    upd.releases_dir.mkdir(parents=True, exist_ok=True)
    extract_dir = upd.releases_dir / version
    upd._unpack(tarball, extract_dir)

    # the extract dir IS the app root after unpacking
    assert (extract_dir / "pyproject.toml").is_file()
    assert (extract_dir / "requirements.txt").is_file()
    assert (extract_dir / "shortforge" / "__init__.py").is_file()
    assert not any(p.is_dir() and (p / "pyproject.toml").exists()
                   for p in extract_dir.iterdir())

    # real venv + dependency install + import/version health check
    upd._build_environment(extract_dir, version)
    (extract_dir / "VERSION").write_text(version, encoding="utf-8")
    upd.health_check(extract_dir)   # raises UpdateError on failure


def test_flatten_is_noop_on_root_layout(tmp_home, tmp_path):
    from shortforge.config import load_config

    cfg = load_config()
    d = tmp_path / "app"
    (d / "shortforge").mkdir(parents=True)
    (d / "shortforge" / "__init__.py").write_text(
        '__version__ = "9.9.9"\n', encoding="utf-8")
    (d / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    Updater._flatten_app_root(d)
    # untouched: package still in place, no stray moves
    assert (d / "shortforge" / "__init__.py").exists()
    assert (d / "pyproject.toml").exists()


def test_flatten_ignores_ambiguous_wrappers(tmp_home, tmp_path):
    from shortforge.config import load_config

    cfg = load_config()
    d = tmp_path / "app"
    # two candidate dirs → refuse to guess (leave archive as-is)
    (d / "a").mkdir(parents=True)
    (d / "a" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (d / "b").mkdir()
    (d / "b" / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    Updater._flatten_app_root(d)
    assert (d / "a" / "pyproject.toml").exists()
    assert (d / "b" / "pyproject.toml").exists()
    # no pyproject anywhere → nothing to do
    e = tmp_path / "empty"
    e.mkdir()
    (e / "only-dir").mkdir()
    Updater._flatten_app_root(e)
    assert (e / "only-dir").exists()
