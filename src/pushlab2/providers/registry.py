"""声明式动态供应商插件注册表（Layer 3）。

职责：
- 由 ``config/providers.yaml`` 驱动插件列表与参数；
- 通过 ``importlib`` 动态按需加载插件模块，零静态兄弟插件互导。
"""

from __future__ import annotations

from collections.abc import Callable
import importlib
from typing import Any

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import ProviderConfigSpec
from pushlab2.core.errors import ConfigError
from pushlab2.core.http_client import HttpClient
from pushlab2.core.vault import Vault
from pushlab2.providers.base import ImageProviderPlugin

PluginFactory = Callable[..., ImageProviderPlugin]

# 默认插件模块路径映射（仅存储字符串，零静态导入）
_DEFAULT_PLUGIN_MODULES: dict[str, tuple[str, str]] = {
    "seedream55": ("pushlab2.providers.plugins.seedream55", "Seedream55Plugin"),
    "gpt_image_26": ("pushlab2.providers.plugins.gpt_image_26", "GptImage26Plugin"),
    "nano_banana_3": ("pushlab2.providers.plugins.nano_banana_3", "NanoBanana3Plugin"),
    "codex_native": ("pushlab2.providers.plugins.codex_native.plugin", "CodexNativePlugin"),
}


class ProviderRegistry:
    """基于 ``config/providers.yaml`` 的动态插件注册表。"""

    def __init__(self, config_loader: ConfigLoader | None = None) -> None:
        self._config_loader = config_loader if config_loader is not None else ConfigLoader()
        self._factories: dict[str, PluginFactory] = {}

    def register_factory(self, provider_id: str, factory: PluginFactory) -> None:
        key = provider_id.strip()
        if not key:
            raise ConfigError("provider_id 不能为空")
        self._factories[key] = factory

    def list_configs(self, *, enabled_only: bool = True) -> list[ProviderConfigSpec]:
        cfg = self._config_loader.load_providers()
        if enabled_only:
            return [p for p in cfg.providers if p.enabled]
        return list(cfg.providers)

    def list_plugin_ids(self, *, enabled_only: bool = True) -> list[str]:
        return [p.provider_id for p in self.list_configs(enabled_only=enabled_only)]

    def get_config(self, provider_id: str) -> ProviderConfigSpec:
        return self._config_loader.get_provider(provider_id)

    def _resolve_default_factory(self, provider_id: str) -> PluginFactory:
        module_info = _DEFAULT_PLUGIN_MODULES.get(provider_id)
        if module_info is None:
            candidate_module = f"pushlab2.providers.plugins.{provider_id}"
            module = importlib.import_module(candidate_module)
            builder = getattr(module, "build_plugin", None)
            if callable(builder):
                return builder
            raise ConfigError(f"插件模块 {candidate_module} 缺少 build_plugin 工厂函数")

        module_path, class_name = module_info
        module = importlib.import_module(module_path)
        builder = getattr(module, "build_plugin", None)
        if callable(builder):
            return builder
        cls = getattr(module, class_name, None)
        if cls is None:
            raise ConfigError(f"插件模块 {module_path} 缺少类 {class_name}")
        return cls

    def get_plugin(
        self,
        provider_id: str,
        *,
        http_client: HttpClient | None = None,
        vault: Vault | None = None,
        **extra_kwargs: Any,
    ) -> ImageProviderPlugin:
        spec = self.get_config(provider_id)
        if not spec.enabled:
            raise ConfigError(f"供应商插件已禁用: {provider_id}")
        factory = self._factories.get(provider_id)
        if factory is None:
            factory = self._resolve_default_factory(provider_id)

        kwargs: dict[str, Any] = {"config": spec, **extra_kwargs}
        if http_client is not None:
            kwargs["http_client"] = http_client
        if vault is not None:
            kwargs["vault"] = vault
        try:
            plugin = factory(**kwargs)
        except TypeError:
            # 兼容仅接收 (config,) 的轻量自定义工厂
            plugin = factory(spec)
        return plugin
