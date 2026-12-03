"""Path guard for the shadow ledger.

The ledger may only touch its own root (default: <repo>/shadow_ledger). It must never read or write
production data, allocations, production artifacts or production configs. Every file access in
src/shadow and scripts/shadow_ledger.py goes through `safe_path`.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROOT = REPO_ROOT / "shadow_ledger"

# Whole trees the ledger may never touch. data/ is forbidden as a whole (stricter than data/raw and
# data/allocations alone); artifacts/production and any production config directory are forbidden too.
FORBIDDEN_ROOTS = (
    REPO_ROOT / "data",
    REPO_ROOT / "artifacts" / "production",
    REPO_ROOT / "config",
    REPO_ROOT / "configs",
)


class PathGuardError(RuntimeError):
    """Raised when a ledger file access would leave the ledger root or enter a forbidden tree."""


def _inside(p: Path, root: Path) -> bool:
    return p == root or root in p.parents


def safe_path(path: str | Path, root: Path) -> Path:
    """Resolve `path` and assert it is inside `root` and outside every forbidden tree."""
    p = Path(path).expanduser().resolve()
    r = Path(root).expanduser().resolve()
    for forbidden in FORBIDDEN_ROOTS:
        if _inside(p, forbidden.resolve()):
            raise PathGuardError(f"shadow ledger refuses to touch {p}: inside forbidden tree {forbidden}")
    if not _inside(p, r):
        raise PathGuardError(f"shadow ledger refuses to touch {p}: outside its root {r}")
    return p


def assert_root_ok(root: str | Path) -> Path:
    """The ledger root itself must not be (or sit inside) a forbidden tree."""
    r = Path(root).expanduser().resolve()
    for forbidden in FORBIDDEN_ROOTS:
        if _inside(r, forbidden.resolve()):
            raise PathGuardError(f"shadow ledger root {r} is inside forbidden tree {forbidden}")
    return r


def assert_external_input_ok(path: str | Path) -> Path:
    """Inputs supplied from outside the root (e.g. --book-allocations-dir) must not be forbidden trees."""
    p = Path(path).expanduser().resolve()
    for forbidden in FORBIDDEN_ROOTS:
        if _inside(p, forbidden.resolve()):
            raise PathGuardError(
                f"shadow ledger refuses to read {p}: inside forbidden tree {forbidden} "
                "(export the allocation feed elsewhere first)"
            )
    return p
