"""Signed release manifest verification (section 17.4).

Manifest file (manifest.json) shipped next to the release artifact:
{
  "version": "2.1.0",
  "artifact": "shortforge-2.1.0.tar.gz",
  "sha256": "<hex digest of the artifact>",
  "created_at": "2026-01-01T00:00:00Z",
  "notes": "release notes text"
}
Signature: base64 Ed25519 over the EXACT manifest.json bytes, verified
against a pinned public key. The artifact digest is checked before any
downloaded code is executed.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from .ed25519 import verify as ed_verify

# Pinned release-signing public key (base64, 32 bytes).
# Rotating the key requires a new launcher release.
# The matching private key lives ONLY in the GitHub Actions secret
# SHORTFORGE_RELEASE_SIGNING_KEY (see .github/workflows/release.yml).
PINNED_PUBLIC_KEY_B64 = "6IFy9R8AgsNYfbopiOPl7vx+iZfXAPUq1B0ykL4RYc4="


class ManifestError(RuntimeError):
    pass


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            block = fh.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def parse_manifest(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ManifestError(f"Manifest is not valid JSON: {exc}") from exc
    for key in ("version", "artifact", "sha256"):
        if key not in data:
            raise ManifestError(f"Manifest missing '{key}'")
    return data


def verify_manifest(manifest_bytes: bytes, signature_b64: str,
                    *, public_key_b64: str = PINNED_PUBLIC_KEY_B64) -> dict:
    """Verify the Ed25519 signature, then return the parsed manifest."""
    try:
        pub = base64.b64decode(public_key_b64, validate=True)
        sig = base64.b64decode(signature_b64, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ManifestError(f"Invalid base64 in signature/key: {exc}") from exc
    if not ed_verify(pub, manifest_bytes, sig):
        raise ManifestError(
            "Release manifest signature verification FAILED — "
            "the release is not trusted. Refusing to install."
        )
    return parse_manifest(manifest_bytes)


def verify_artifact(path: Path, expected_sha256: str) -> None:
    actual = sha256_file(path)
    if actual.lower() != expected_sha256.lower():
        raise ManifestError(
            f"Artifact digest mismatch for {path.name}: "
            f"expected {expected_sha256[:16]}…, got {actual[:16]}…"
        )
