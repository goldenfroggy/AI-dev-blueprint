"""C# (.NET 10) stack verification checks."""

from __future__ import annotations

from ai_guard.stacks import Check

CHECKS: list[Check] = [
    Check("dotnet-format", ["dotnet", "format", "--verify-no-changes", "--no-restore"], fast=True),
    Check("dotnet-build", ["dotnet", "build", "--no-restore", "-warnaserror"], fast=False),
    Check("dotnet-test", ["dotnet", "test", "--no-build"], fast=False),
]
