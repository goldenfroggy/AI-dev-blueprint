"""Staging-stable working-tree fingerprint computation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from ai_guard.core.gitutil import (
    ZERO_SHA,
    get_head_sha,
    hash_object_stdin_paths,
    list_changed_paths_vs_head,
    list_untracked_files,
)
from ai_guard.core.globs import match_glob


@dataclass(frozen=True, slots=True)
class TreeFingerprint:
    """Snapshot of HEAD SHA and working-tree content hash."""

    head: str
    fingerprint: str
    paths: tuple[str, ...]


def compute_tree_fingerprint(repo_root: Path) -> TreeFingerprint:
    """Compute SHA-256 tree fingerprint invariant across git staging."""
    head = get_head_sha(repo_root) or ZERO_SHA
    raw_paths = set(list_changed_paths_vs_head(repo_root)) | set(
        list_untracked_files(repo_root)
    )
    sorted_paths = tuple(
        sorted(p for p in raw_paths if not match_glob(p, ".verify/**"))
    )

    existing = [p for p in sorted_paths if (repo_root / p).is_file()]
    blobs = hash_object_stdin_paths(repo_root, existing)

    hasher = hashlib.sha256()
    hasher.update(f"{head}\n".encode("utf-8"))
    for rel_path in sorted_paths:
        blob_sha = blobs.get(rel_path, "DELETED")
        hasher.update(f"{rel_path}\0{blob_sha}\n".encode("utf-8"))

    return TreeFingerprint(
        head=head,
        fingerprint=hasher.hexdigest(),
        paths=sorted_paths,
    )
