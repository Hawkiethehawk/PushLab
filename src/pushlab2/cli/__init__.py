"""PushLab v2 确定性 JSON CLI 入口包（Layer 7）。"""

from __future__ import annotations

from typing import Any


def __getattr__(name: str) -> Any:
    if name in {"build_parser", "main"}:
        from pushlab2.cli import main as _main_mod

        return getattr(_main_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["build_parser", "main"]
