"""AST 静态依赖方向守护与禁用词扫描测试。"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src" / "pushlab2"
SCHEMAS_DIR = REPO_ROOT / "config" / "_schemas"

# 各顶层子包允许依赖的 pushlab2.* 目标子包集合
ALLOWED_DEPS: dict[str, frozenset[str]] = {
    "core": frozenset(),
    "storage": frozenset({"core"}),
    "stages": frozenset({"core", "storage"}),
    "providers": frozenset({"core", "storage"}),
    "delivery": frozenset({"core", "storage"}),
    "pipeline": frozenset({"core", "storage", "stages", "providers", "delivery"}),
    "api": frozenset({"core", "storage", "stages", "providers", "delivery", "pipeline"}),
    "cli": frozenset({"core", "storage", "stages", "providers", "delivery", "pipeline", "api"}),
}

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aitak_reference", re.compile(r"aitak", re.IGNORECASE)),
    ("legacy_920_reference", re.compile(r"(?<!\d)920(?!\d)")),
    ("legacy_950_reference", re.compile(r"(?<!\d)950(?!\d)")),
)


def _iter_source_files(layer_dir: Path) -> list[Path]:
    if not layer_dir.exists():
        return []
    return sorted(p for p in layer_dir.rglob("*.py") if "__pycache__" not in p.parts)


def _resolve_relative_import(file_path: Path, module: str | None, level: int) -> str:
    rel_parts = list(file_path.relative_to(SRC_ROOT).parts[:-1])
    if level > 1:
        trim = level - 1
        rel_parts = rel_parts[:-trim] if trim <= len(rel_parts) else []
    base = ["pushlab2", *rel_parts]
    if module:
        base.extend(module.split("."))
    return ".".join(base)


def _extract_internal_imports(file_path: Path) -> list[str]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "pushlab2" or alias.name.startswith("pushlab2."):
                    imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                resolved = _resolve_relative_import(file_path, node.module, node.level)
                if resolved == "pushlab2" or resolved.startswith("pushlab2."):
                    imports.append(resolved)
                    for alias in node.names:
                        if alias.name != "*":
                            imports.append(f"{resolved}.{alias.name}")
            elif node.module and (node.module == "pushlab2" or node.module.startswith("pushlab2.")):
                imports.append(node.module)
                for alias in node.names:
                    if alias.name != "*":
                        imports.append(f"{node.module}.{alias.name}")
    return imports


def _extract_plugin_name(rel_parts: tuple[str, ...]) -> str | None:
    if len(rel_parts) >= 3 and rel_parts[0] == "providers" and rel_parts[1] == "plugins":
        name = rel_parts[2]
        if name.endswith(".py"):
            stem = name[:-3]
            return None if stem == "__init__" else stem
        return name
    return None


def test_layer_dependencies_are_unidirectional() -> None:
    violations: list[str] = []
    for layer, allowed in ALLOWED_DEPS.items():
        layer_dir = SRC_ROOT / layer
        if not layer_dir.exists():
            # 后续波次尚未落地的层级自动跳过，落地后立即受约束
            continue
        for py_file in _iter_source_files(layer_dir):
            rel = py_file.relative_to(SRC_ROOT)
            for target in _extract_internal_imports(py_file):
                parts = target.split(".")
                if len(parts) < 2:
                    continue
                target_layer = parts[1]
                if target_layer == layer:
                    continue
                if target_layer not in allowed:
                    violations.append(
                        f"{rel.as_posix()} ({layer}) 违规依赖 {target} (允许: {sorted(allowed)})"
                    )
    assert not violations, "发现跨层依赖违规:\n" + "\n".join(violations)


def test_sibling_provider_plugins_are_isolated() -> None:
    plugins_dir = SRC_ROOT / "providers" / "plugins"
    if not plugins_dir.exists():
        return
    violations: list[str] = []
    for py_file in _iter_source_files(plugins_dir):
        rel = py_file.relative_to(SRC_ROOT)
        self_plugin = _extract_plugin_name(rel.parts)
        if not self_plugin:
            continue
        for target in _extract_internal_imports(py_file):
            parts = target.split(".")
            if len(parts) >= 4 and parts[1] == "providers" and parts[2] == "plugins":
                other = parts[3]
                if other != "__init__" and other != self_plugin:
                    violations.append(
                        f"{rel.as_posix()} (plugin={self_plugin}) 禁止依赖兄弟插件 {other} ({target})"
                    )
    assert not violations, "发现兄弟插件互导:\n" + "\n".join(violations)


def test_zero_forbidden_legacy_references_in_src() -> None:
    violations: list[str] = []
    for py_file in _iter_source_files(SRC_ROOT):
        text = py_file.read_text(encoding="utf-8")
        rel = py_file.relative_to(SRC_ROOT).as_posix()
        for label, pattern in _FORBIDDEN_PATTERNS:
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                violations.append(f"{rel}:{line_no} 命中禁用引用 ({label}): {match.group(0)!r}")
    assert not violations, "源码中存在禁用历史引用:\n" + "\n".join(violations)


def test_json_schemas_are_valid() -> None:
    expected = {
        "category.schema.json",
        "regions.schema.json",
        "styles.schema.json",
        "cta_presets.schema.json",
        "providers.schema.json",
    }
    actual = {p.name for p in SCHEMAS_DIR.glob("*.json")}
    assert expected.issubset(actual)
    for name in expected:
        doc = json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))
        assert doc["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert doc["type"] == "object"
