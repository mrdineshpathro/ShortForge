"""Update mechanism: versions, signed manifests, install/rollback.

Crypto, manifest and version helpers are stdlib-only and import
eagerly — the release workflow's sign/verify steps run on a bare
Python interpreter without the application's third-party deps
(python-dotenv). The installer (`Updater`) pulls in
`shortforge.config`, so those names are resolved lazily on first
attribute access (PEP 562).
"""

from .versions import Version, is_newer
from .manifest import (
    verify_manifest, verify_artifact, parse_manifest, sha256_file,
    ManifestError, PINNED_PUBLIC_KEY_B64,
)

__all__ = [
    "Version", "is_newer",
    "verify_manifest", "verify_artifact", "parse_manifest", "sha256_file",
    "ManifestError", "PINNED_PUBLIC_KEY_B64",
    "Updater", "UpdateError", "UpdatePending", "ProcessLock",
    "ReleaseInfo", "sf_home",
]

# names provided by .updater (which needs shortforge.config -> dotenv)
_LAZY_UPDATER = frozenset({
    "Updater", "UpdateError", "UpdatePending", "ProcessLock",
    "ReleaseInfo", "sf_home",
})


def __getattr__(name: str):
    if name in _LAZY_UPDATER:
        from .updater import (
            Updater, UpdateError, UpdatePending, ProcessLock,
            ReleaseInfo, sf_home,
        )
        value = {
            "Updater": Updater,
            "UpdateError": UpdateError,
            "UpdatePending": UpdatePending,
            "ProcessLock": ProcessLock,
            "ReleaseInfo": ReleaseInfo,
            "sf_home": sf_home,
        }[name]
        globals()[name] = value  # cache; avoid re-import cost
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | _LAZY_UPDATER)
