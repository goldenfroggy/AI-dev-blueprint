"""Staging-stable working-tree fingerprint computation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from ai_guard.core.gitutil import (
    EMPTY_TREE_SHA,
    ZERO_SHA,
    get_head_sha,
    get_merge_base,
    hash_object_stdin_paths,
    list_changed_paths_range,
    list_changed_paths_vs_head,
    list_untracked_files,
    ls_tree_blobs,
    run_git,
)
from ai_guard.core.globs import match_glob, normalize_path


@dataclass(frozen=True, slots=True)
class TreeFingerprint:
    """Snapshot of HEAD SHA and working-tree content hash."""

    head: str
    fingerprint: str
    paths: tuple[str, ...]


def _hash_tree_blobs(
    anchor: str,
    sorted_paths: tuple[str, ...],
    blobs: dict[str, str],
) -> TreeFingerprint:
    hasher = hashlib.sha256()
    hasher.update(f"{anchor}\n".encode("utf-8"))
    for rel_path in sorted_paths:
        blob_sha = blobs.get(rel_path, "DELETED")
        hasher.update(f"{rel_path}\0{blob_sha}\n".encode("utf-8"))
    return TreeFingerprint(
        head=anchor,
        fingerprint=hasher.hexdigest(),
        paths=sorted_paths,
    )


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
    return _hash_tree_blobs(head, sorted_paths, blobs)


def compute_working_range_fingerprint(
    repo_root: Path,
    base_ref: str,
) -> TreeFingerprint:
    """Compute SHA-256 fingerprint from merge-base(base_ref, HEAD) to current working tree."""
    anchor = (
        EMPTY_TREE_SHA
        if base_ref == EMPTY_TREE_SHA
        else get_merge_base(repo_root, base_ref, "HEAD")
    )
    diff_out = run_git(
        ["diff", anchor, "--name-only", "--no-renames", "-z"],
        cwd=repo_root,
    ).stdout
    tracked_changed = {
        normalize_path(entry)
        for entry in diff_out.split("\0")
        if entry
    }
    raw_paths = tracked_changed | set(list_untracked_files(repo_root))
    sorted_paths = tuple(
        sorted(p for p in raw_paths if not match_glob(p, ".verify/**"))
    )
    existing = [p for p in sorted_paths if (repo_root / p).is_file()]
    blobs = hash_object_stdin_paths(repo_root, existing)
    return _hash_tree_blobs(anchor, sorted_paths, blobs)


def compute_range_fingerprint(
    repo_root: Path,
    base_ref: str,
    head_ref: str = "HEAD",
) -> TreeFingerprint:
    """Compute SHA-256 range fingerprint between merge-base(base_ref, head_ref) and head_ref."""
    anchor = (
        EMPTY_TREE_SHA
        if base_ref == EMPTY_TREE_SHA
        else get_merge_base(repo_root, base_ref, head_ref)
    )
    raw_paths = list_changed_paths_range(repo_root, anchor, head_ref)
    sorted_paths = tuple(
        sorted(p for p in raw_paths if not match_glob(p, ".verify/**"))
    )
    blobs = ls_tree_blobs(repo_root, head_ref, sorted_paths)
    return _hash_tree_blobs(anchor, sorted_paths, blobs)
