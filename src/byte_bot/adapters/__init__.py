"""Static reviewed adapter-name registry.

Importing the package must not eagerly import adapter implementations: config and
legacy adapters depend on each other at module-load time. Runtime code imports the
specific reviewed implementation it needs.
"""

from __future__ import annotations

ADAPTER_NAMES: tuple[str, ...] = (
    "codex-exec-jsonl",
    "legacy-command",
    "opencode-http",
)

__all__ = ["ADAPTER_NAMES"]
