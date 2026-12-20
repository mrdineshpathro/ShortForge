#!/usr/bin/env python3
"""Sign a ShortForge release manifest with the Ed25519 release key.

Used by .github/workflows/release.yml (and manually for hotfixes):

    export SHORTFORGE_RELEASE_SIGNING_KEY='<base64 secret key>'
    python tools/sign_release.py dist/shortforge-2.1.0.tar.gz \
        --version 2.1.0 --notes-file notes.md --out dist/

Outputs next to the artifact:
    manifest.json       {version, artifact, sha256, created_at, notes}
    manifest.json.sig   base64 Ed25519 signature over the EXACT bytes

The matching PUBLIC key is pinned in shortforge/update/manifest.py.
The secret must NEVER be committed to the repository.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from shortforge.update import ed25519                     # noqa: E402
from shortforge.update.manifest import sha256_file        # noqa: E402


def build_manifest(artifact: Path, version: str, notes: str) -> bytes:
    payload = {
        "version": version.lstrip("vV"),
        "artifact": artifact.name,
        "sha256": sha256_file(artifact),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "notes": notes,
    }
    # Deterministic bytes — these exact bytes get signed and shipped.
    return json.dumps(payload, indent=2, sort_keys=True,
                      ensure_ascii=False).encode("utf-8")


def load_secret() -> bytes:
    raw = os.environ.get("SHORTFORGE_RELEASE_SIGNING_KEY", "").strip()
    if not raw:
        sys.exit(
            "SHORTFORGE_RELEASE_SIGNING_KEY is not set.\n"
            "Generate a keypair:\n"
            "  python -c \"from shortforge.update import ed25519; "
            "s,p=ed25519.keypair_b64(); print('secret',s); print('public',p)\"\n"
            "Store the secret ONLY as the GitHub Actions secret "
            "SHORTFORGE_RELEASE_SIGNING_KEY."
        )
    try:
        secret = base64.b64decode(raw, validate=True)
    except Exception as exc:                              # noqa: BLE001
        sys.exit(f"SHORTFORGE_RELEASE_SIGNING_KEY is not valid base64: {exc}")
    if len(secret) != 32:
        sys.exit(f"secret key must decode to 32 bytes, got {len(secret)}")
    return secret


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("artifact", type=Path,
                    help="release tarball (shortforge-X.Y.Z.tar.gz)")
    ap.add_argument("--version", required=True,
                    help="release version, e.g. 2.1.0")
    ap.add_argument("--notes", default="",
                    help="release notes text (or use --notes-file)")
    ap.add_argument("--notes-file", type=Path,
                    help="file containing release notes")
    ap.add_argument("--out", type=Path,
                    help="output directory (default: artifact's directory)")
    ap.add_argument("--verify", action="store_true",
                    help="verify an existing manifest+sig instead of signing")
    args = ap.parse_args(argv)

    if not args.artifact.is_file():
        sys.exit(f"artifact not found: {args.artifact}")

    notes = args.notes
    if args.notes_file:
        notes = args.notes_file.read_text(encoding="utf-8")

    out_dir = args.out or args.artifact.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    sig_path = out_dir / "manifest.json.sig"

    if args.verify:
        from shortforge.update.manifest import verify_manifest
        pub = os.environ.get("SHORTFORGE_RELEASE_PUBLIC_KEY", "").strip()
        kwargs = {"public_key_b64": pub} if pub else {}
        parsed = verify_manifest(
            manifest_path.read_bytes(),
            sig_path.read_text(encoding="utf-8").strip(),
            **kwargs,
        )
        from shortforge.update.manifest import verify_artifact
        verify_artifact(args.artifact, parsed["sha256"])
        print(f"OK: {parsed['artifact']} (version {parsed['version']}) "
              "signature and digest verified.")
        return 0

    secret = load_secret()
    manifest_bytes = build_manifest(args.artifact, args.version, notes)
    signature = ed25519.sign(secret, manifest_bytes)

    manifest_path.write_bytes(manifest_bytes)
    sig_path.write_text(base64.b64encode(signature).decode() + "\n",
                        encoding="utf-8")

    pub = ed25519.public_key(secret)
    print(f"signed   : {manifest_path}")
    print(f"signature: {sig_path}")
    print(f"public   : {base64.b64encode(pub).decode()}")
    print(f"sha256   : {json.loads(manifest_bytes)['sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
