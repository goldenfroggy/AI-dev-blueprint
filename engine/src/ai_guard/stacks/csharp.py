"""C# (.NET 10) stack verification checks."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path

from ai_guard.stacks import Check

CHECKS: list[Check] = [
    Check("dotnet-format", ["dotnet", "format", "--verify-no-changes", "--no-restore"], fast=True),
    Check("dotnet-build", ["dotnet", "build", "--no-restore", "-warnaserror"], fast=False),
    Check("dotnet-test", ["dotnet", "test", "--no-build"], fast=False),
]


def find_csharp_projects(repo_root: Path) -> list[Path]:
    """Return sorted regular non-symlink .csproj files under src/ and tests/."""
    csprojs: list[Path] = []
    for folder_name in ("src", "tests"):
        folder = repo_root / folder_name
        if not folder.is_dir() or folder.is_symlink():
            continue
        for dirpath, dirnames, filenames in os.walk(
            folder, topdown=True, followlinks=False
        ):
            current_dir = Path(dirpath)
            dirnames[:] = [
                d
                for d in dirnames
                if d not in ("bin", "obj") and not (current_dir / d).is_symlink()
            ]
            for filename in filenames:
                if not filename.endswith(".csproj"):
                    continue
                full = current_dir / filename
                if full.is_file() and not full.is_symlink():
                    csprojs.append(full)
    csprojs.sort(key=lambda p: p.relative_to(repo_root).as_posix())
    return csprojs


def find_missing_restore_projects(csprojs: Sequence[Path]) -> list[Path]:
    """Return projects missing obj/project.assets.json."""
    return [
        csproj
        for csproj in csprojs
        if not (csproj.parent / "obj" / "project.assets.json").is_file()
    ]


def csharp_restore_argv_if_needed(repo_root: Path) -> list[str] | None:
    """Return dotnet restore argv when any C# project lacks restore assets."""
    csprojs = find_csharp_projects(repo_root)
    if not csprojs or not find_missing_restore_projects(csprojs):
        return None
    has_lockfile = (repo_root / "packages.lock.json").is_file() or any(
        (csproj.parent / "packages.lock.json").is_file() for csproj in csprojs
    )
    if has_lockfile:
        return ["dotnet", "restore", "--locked-mode"]
    return ["dotnet", "restore"]
