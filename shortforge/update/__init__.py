"""Update mechanism: versions, signed manifests, install/rollback."""

from .versions import Version, is_newer
from .manifest import (
    verify_manifest, verify_artifact, parse_manifest, sha256_file,
    ManifestError, PINNED_PUBLIC_KEY_B64,
)
from .updater import (
    Updater, UpdateError, UpdatePending, ProcessLock, ReleaseInfo, sf_home,
)

__all__ = [
    "Version", "is_newer",
    "verify_manifest", "verify_artifact", "parse_manifest", "sha256_file",
    "ManifestError", "PINNED_PUBLIC_KEY_B64",
    "Updater", "UpdateError", "UpdatePending", "ProcessLock",
    "ReleaseInfo", "sf_home",
]
