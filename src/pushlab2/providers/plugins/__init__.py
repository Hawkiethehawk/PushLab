"""内置生图供应商插件发现元数据（Layer 3）。

约束：
- 仅暴露字符串模块路径与元数据，严禁静态导入任何兄弟插件模块，
  以保持 ``test_sibling_provider_plugins_are_isolated`` 隔离约束。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class PluginModuleMeta:
    """内置插件模块的只读发现元数据。"""

    provider_id: str
    module_path: str
    class_name: str
    default_geometry_mode: str
    execution_topology: str


BUILTIN_PLUGIN_SPECS: tuple[PluginModuleMeta, ...] = (
    PluginModuleMeta(
        provider_id="seedream55",
        module_path="pushlab2.providers.plugins.seedream55",
        class_name="Seedream55Plugin",
        default_geometry_mode="exact_ratio",
        execution_topology="master_then_parallel_3",
    ),
    PluginModuleMeta(
        provider_id="gpt_image_26",
        module_path="pushlab2.providers.plugins.gpt_image_26",
        class_name="GptImage26Plugin",
        default_geometry_mode="safe_band_extract",
        execution_topology="master_then_parallel_3",
    ),
    PluginModuleMeta(
        provider_id="codex_native",
        module_path="pushlab2.providers.plugins.codex_native.plugin",
        class_name="CodexNativePlugin",
        default_geometry_mode="safe_band_extract",
        execution_topology="native_tool_session",
    ),
    PluginModuleMeta(
        provider_id="nano_banana_3",
        module_path="pushlab2.providers.plugins.nano_banana_3",
        class_name="NanoBanana3Plugin",
        default_geometry_mode="probe_pending",
        execution_topology="master_then_parallel_3",
    ),
)

BUILTIN_PLUGIN_IDS: tuple[str, ...] = tuple(spec.provider_id for spec in BUILTIN_PLUGIN_SPECS)


def discover_plugin_modules() -> dict[str, tuple[str, str]]:
    """返回 ``provider_id -> (module_path, class_name)`` 静态注册映射（零动态导入副作用）。"""
    return {spec.provider_id: (spec.module_path, spec.class_name) for spec in BUILTIN_PLUGIN_SPECS}


__all__ = [
    "BUILTIN_PLUGIN_IDS",
    "BUILTIN_PLUGIN_SPECS",
    "PluginModuleMeta",
    "discover_plugin_modules",
]
