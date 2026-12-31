"""声明式外部 YAML 配置加载器（Layer 0）。

职责：
- 从 ``config/`` 读取并校验 ``regions.yaml``、``styles.yaml``、``cta_presets.yaml``、``providers.yaml``；
- 支持从 ``config/categories/*.yaml`` 动态热重载品类配置；
- 零硬编码品类名称、模型白名单、尺寸或 URL。
"""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

from pydantic import ValidationError
import yaml

from pushlab2.core.contracts import (
    CategorySpec,
    CtaPresetsConfig,
    ProviderConfigSpec,
    ProvidersConfig,
    RegionsConfig,
    RegionSpec,
    StylesConfig,
    StyleSpec,
)
from pushlab2.core.errors import ConfigError


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"配置文件不存在: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw)
    except Exception as exc:
        raise ConfigError(f"读取 YAML 失败 ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件根节点必须为映射对象: {path}")
    return data


def _validate_model(model_cls: type[Any], payload: dict[str, Any], source: Path) -> Any:
    try:
        return model_cls.model_validate(payload)
    except ValidationError as exc:
        raise ConfigError(f"配置校验失败 ({source}): {exc}") from exc


class ConfigLoader:
    """线程安全的声明式配置加载器，支持品类热重载。"""

    def __init__(self, config_dir: Path | str = Path("config")) -> None:
        self.config_dir = Path(config_dir).expanduser().resolve()
        self._lock = threading.RLock()
        self._regions: RegionsConfig | None = None
        self._styles: StylesConfig | None = None
        self._cta_presets: CtaPresetsConfig | None = None
        self._providers: ProvidersConfig | None = None
        self._categories: dict[str, CategorySpec] | None = None

    @property
    def categories_dir(self) -> Path:
        return self.config_dir / "categories"

    def load_regions(self, *, reload: bool = False) -> RegionsConfig:
        with self._lock:
            if self._regions is None or reload:
                path = self.config_dir / "regions.yaml"
                self._regions = _validate_model(RegionsConfig, _load_yaml_dict(path), path)
            return self._regions

    def get_region(self, region_code: str, *, allow_fallback: bool = True) -> RegionSpec:
        cfg = self.load_regions()
        target = region_code.strip().upper()
        for region in cfg.regions:
            if region.region_code.upper() == target:
                return region
        if allow_fallback:
            for region in cfg.regions:
                if region.region_code.upper() == cfg.fallback_region.upper() or region.is_fallback:
                    return region
        raise ConfigError(f"未找到地区配置: {region_code}")

    def load_styles(self, *, reload: bool = False) -> StylesConfig:
        with self._lock:
            if self._styles is None or reload:
                path = self.config_dir / "styles.yaml"
                self._styles = _validate_model(StylesConfig, _load_yaml_dict(path), path)
            return self._styles

    def list_styles_for_category(self, category: CategorySpec, *, enabled_only: bool = True) -> list[StyleSpec]:
        cfg = self.load_styles()
        allowed = set(category.allowed_styles)
        excluded = set(category.excluded_styles)
        result: list[StyleSpec] = []
        for style in cfg.styles:
            if enabled_only and not style.enabled:
                continue
            if allowed and style.style_id not in allowed:
                continue
            if style.style_id in excluded:
                continue
            if style.game_only and not category.is_game:
                continue
            result.append(style)
        return result

    def load_cta_presets(self, *, reload: bool = False) -> CtaPresetsConfig:
        with self._lock:
            if self._cta_presets is None or reload:
                path = self.config_dir / "cta_presets.yaml"
                self._cta_presets = _validate_model(CtaPresetsConfig, _load_yaml_dict(path), path)
            return self._cta_presets

    def load_providers(self, *, reload: bool = False) -> ProvidersConfig:
        with self._lock:
            if self._providers is None or reload:
                path = self.config_dir / "providers.yaml"
                self._providers = _validate_model(ProvidersConfig, _load_yaml_dict(path), path)
            return self._providers

    def get_provider(self, provider_id: str) -> ProviderConfigSpec:
        cfg = self.load_providers()
        target = provider_id.strip()
        for provider in cfg.providers:
            if provider.provider_id == target:
                return provider
        raise ConfigError(f"未找到供应商插件配置: {provider_id}")

    def load_categories(self, *, reload: bool = False) -> dict[str, CategorySpec]:
        with self._lock:
            if self._categories is not None and not reload:
                return dict(self._categories)
            loaded: dict[str, CategorySpec] = {}
            cat_dir = self.categories_dir
            if cat_dir.exists() and cat_dir.is_dir():
                for path in sorted(cat_dir.glob("*.yaml")):
                    spec: CategorySpec = _validate_model(CategorySpec, _load_yaml_dict(path), path)
                    if spec.category_id in loaded:
                        raise ConfigError(f"重复的品类 ID '{spec.category_id}': {path}")
                    loaded[spec.category_id] = spec
            self._categories = loaded
            return dict(loaded)

    def reload_categories(self) -> dict[str, CategorySpec]:
        """强制重新扫描 ``config/categories/*.yaml`` 并返回最新品类映射。"""
        return self.load_categories(reload=True)

    def get_category(self, category_id: str, *, auto_reload_if_missing: bool = True) -> CategorySpec:
        categories = self.load_categories()
        if category_id in categories:
            return categories[category_id]
        if auto_reload_if_missing:
            categories = self.reload_categories()
            if category_id in categories:
                return categories[category_id]
        raise ConfigError(f"未找到品类配置: {category_id}")

    def reload_all(self) -> None:
        with self._lock:
            self.load_regions(reload=True)
            self.load_styles(reload=True)
            self.load_cta_presets(reload=True)
            self.load_providers(reload=True)
            self.reload_categories()
