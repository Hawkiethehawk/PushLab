"""PushLab v2 生图供应商插件协议与公共契约辅助（Layer 3）。

职责：
- 定义引擎无关的 ``ImageProviderPlugin`` Protocol；
- 提供严格上游血缘校验 ``verify_upstream_binding(intent, snapshot)``；
- 提供凭据解析、文件摘要与资产 ID 构造等无副作用公共工具。

约束：
- 零导入 ``stages/``、``delivery/``、``pipeline/`` 或任何具体插件实现。
"""

from __future__ import annotations

from collections.abc import Sequence
import hashlib
import os
from pathlib import Path
import tempfile
from typing import Any, Literal, Protocol, runtime_checkable

from pushlab2.core.contracts import (
    CanvasCapabilities,
    CategorySpec,
    CreativeIntent,
    CtaPresetsConfig,
    FinalizedSetResult,
    ProviderConfigSpec,
    ProviderHealthReport,
    RawGenerationResult,
    ReferencePoolSnapshot,
    RenderedPromptSet,
    StyleSpec,
    sha256_hex,
)
from pushlab2.core.errors import ValidationBlockedError
from pushlab2.core.vault import RedactedSecret, Vault

MASTER_SPEC_KEY = "exact_625"
STANDARD_SPEC_KEYS: tuple[str, ...] = ("exact_625", "exact_500", "exact_265", "exact_160")
WIDE_SPEC_KEYS: frozenset[str] = frozenset({"exact_625", "exact_500"})
NARROW_SPEC_KEYS: frozenset[str] = frozenset({"exact_265", "exact_160"})

TARGET_SIZES: dict[str, tuple[int, int]] = {
    "exact_625": (970, 625),
    "exact_500": (975, 500),
    "exact_265": (970, 265),
    "exact_160": (970, 160),
}


def compute_bytes_sha256(data: bytes) -> str:
    """计算字节内容的 SHA-256 十六进制摘要。"""
    return sha256_hex(data)


def compute_file_sha256(path: Path | str) -> str:
    """流式计算本地文件 SHA-256 十六进制摘要。"""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_bytes(path: Path | str, payload: bytes) -> Path:
    """原子写入二进制文件，防止中断产生半成品。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{target.name}-", suffix=".tmp", dir=target.parent, delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return target


def make_asset_id(batch_id: str, intent_id: str, spec_key: str) -> str:
    """生成确定性交付资产 ID。"""
    return f"asset_{sha256_hex(f'{batch_id}:{intent_id}:{spec_key}')[:16]}"


def _read_attr_or_mapping(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        return obj.get(name)
    value = getattr(obj, name, None)
    if value is not None:
        return value
    extra = getattr(obj, "__pydantic_extra__", None)
    if isinstance(extra, dict):
        return extra.get(name)
    return None


def get_snapshot_fingerprint(snapshot: Any) -> str:
    """提取参考池快照指纹（兼容 ``fingerprint`` 与 ``snapshot_hash`` 字段）。"""
    fp = _read_attr_or_mapping(snapshot, "fingerprint")
    if isinstance(fp, str) and fp.strip():
        return fp.strip()
    digest = _read_attr_or_mapping(snapshot, "snapshot_hash")
    if isinstance(digest, str) and digest.strip():
        return digest.strip()
    return ""


def get_intent_snapshot_fingerprint(intent: Any) -> str:
    """提取 ``CreativeIntent`` 上绑定的快照指纹。"""
    fp = _read_attr_or_mapping(intent, "snapshot_fingerprint")
    if isinstance(fp, str) and fp.strip():
        return fp.strip()
    pillar = _read_attr_or_mapping(intent, "pillar_trace")
    nested = _read_attr_or_mapping(pillar, "snapshot_fingerprint")
    if isinstance(nested, str) and nested.strip():
        return nested.strip()
    return ""


def get_intent_inspiration_run_id(intent: Any) -> str:
    """提取 ``CreativeIntent`` 上的 ``inspiration_run_id``。"""
    run_id = _read_attr_or_mapping(intent, "inspiration_run_id")
    if isinstance(run_id, str) and run_id.strip():
        return run_id.strip()
    pillar = _read_attr_or_mapping(intent, "pillar_trace")
    nested = _read_attr_or_mapping(pillar, "inspiration_run_id")
    if isinstance(nested, str) and nested.strip():
        return nested.strip()
    return ""


def get_master_reference_paths(snapshot: Any) -> tuple[str, ...]:
    """提取冻结快照中绑定的主视觉参考图路径列表。"""
    raw = _read_attr_or_mapping(snapshot, "master_reference_paths")
    if not raw:
        return ()
    if isinstance(raw, (str, Path)):
        text = str(raw).strip()
        return (text,) if text else ()
    paths: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text:
            paths.append(text)
    return tuple(paths)


def verify_upstream_binding(intent: Any, snapshot: Any) -> tuple[str, str]:
    """严格校验 Stage 3 -> Stage 4 上游血缘契约。

    强制断言：
    1. ``intent.inspiration_run_id`` 非空；
    2. ``snapshot`` 具有有效指纹（``fingerprint`` 或 ``snapshot_hash``）；
    3. ``intent.snapshot_fingerprint == snapshot.fingerprint``；
    4. 若 ``intent`` 提供 ``verify_fingerprint()`` 且 ``fingerprint`` 已设置，则校验其完整性。

    任一项失败均抛出 ``ValidationBlockedError``。
    """
    if intent is None:
        raise ValidationBlockedError("上游校验阻断：CreativeIntent 为空")
    if snapshot is None:
        raise ValidationBlockedError("上游校验阻断：ReferencePoolSnapshot 为空")

    inspiration_run_id = get_intent_inspiration_run_id(intent)
    if not inspiration_run_id:
        raise ValidationBlockedError(
            "上游校验阻断：intent 缺少有效的 inspiration_run_id",
            details={"intent_id": _read_attr_or_mapping(intent, "intent_id") or ""},
        )

    snapshot_fp = get_snapshot_fingerprint(snapshot)
    if not snapshot_fp:
        raise ValidationBlockedError(
            "上游校验阻断：snapshot 缺少有效的 fingerprint / snapshot_hash",
            details={"snapshot_id": _read_attr_or_mapping(snapshot, "snapshot_id") or ""},
        )

    intent_snap_fp = get_intent_snapshot_fingerprint(intent)
    if not intent_snap_fp or intent_snap_fp != snapshot_fp:
        raise ValidationBlockedError(
            "上游校验阻断：intent.snapshot_fingerprint 与 snapshot 指纹不匹配",
            details={
                "intent_id": _read_attr_or_mapping(intent, "intent_id") or "",
                "intent_snapshot_fingerprint": intent_snap_fp,
                "snapshot_fingerprint": snapshot_fp,
            },
        )

    verify_fn = getattr(intent, "verify_fingerprint", None)
    intent_fp = _read_attr_or_mapping(intent, "fingerprint")
    if callable(verify_fn) and isinstance(intent_fp, str) and intent_fp:
        if not verify_fn():
            raise ValidationBlockedError(
                "上游校验阻断：CreativeIntent 内容指纹校验失败（疑似被篡改）",
                details={"intent_id": _read_attr_or_mapping(intent, "intent_id") or ""},
            )

    return inspiration_run_id, snapshot_fp


def resolve_provider_secret(
    provider_cfg: ProviderConfigSpec,
    *,
    vault: Vault | None = None,
    kind: Literal["api_key", "base_url"],
) -> RedactedSecret | str | None:
    """按 Vault 优先、环境变量兜底的顺序解析供应商凭据或端点。

    ``api_key`` 始终返回 ``RedactedSecret``；``base_url`` 返回去除尾部斜杠的字符串。
    """
    if kind == "api_key":
        vault_ref = provider_cfg.api_key_vault_ref.strip()
        env_name = provider_cfg.api_key_env.strip()
        if vault is not None and vault_ref:
            found = vault.get(vault_ref)
            if found is not None and not found.is_empty():
                return found
        if env_name:
            raw = os.environ.get(env_name, "").strip()
            if raw:
                return RedactedSecret(raw)
        return None

    vault_ref = provider_cfg.base_url_vault_ref.strip()
    env_name = provider_cfg.base_url_env.strip()
    if vault is not None and vault_ref:
        found = vault.get(vault_ref)
        if found is not None and not found.is_empty():
            return found.reveal().strip().rstrip("/")
    if env_name:
        raw = os.environ.get(env_name, "").strip()
        if raw:
            return raw.rstrip("/")
    return None


@runtime_checkable
class ImageProviderPlugin(Protocol):
    """所有生图供应商插件必须实现的统一协议。"""

    provider_id: str
    config: ProviderConfigSpec

    def capabilities(self) -> CanvasCapabilities:
        """返回插件支持的画布尺寸、几何模式与拓扑能力。"""
        ...

    def health_check(self, *, vault: Vault | None = None) -> ProviderHealthReport:
        """执行非计费健康检查（仅检查配置与凭据可用性）。"""
        ...

    def render_prompts(
        self,
        intent: CreativeIntent,
        snapshot: ReferencePoolSnapshot,
        *,
        category: CategorySpec | Any = None,
        style_spec: StyleSpec | None = None,
        cta_presets: CtaPresetsConfig | None = None,
    ) -> RenderedPromptSet:
        """校验上游血缘并将引擎无关 ``CreativeIntent`` 渲染为供应商专属提示词集合。"""
        ...

    def execute_set(
        self,
        prompt_set: RenderedPromptSet,
        *,
        run_id: str,
        output_dir: Path,
        ledger: Any,
        vault: Vault | None = None,
        master_reference_paths: Sequence[str | Path] = (),
        intent: CreativeIntent | None = None,
        snapshot: ReferencePoolSnapshot | None = None,
    ) -> list[RawGenerationResult]:
        """受 ``DispatchLedger`` 保护执行单套 4 张生图请求（严禁重放与超额调用）。"""
        ...

    def finalize_set(
        self,
        raw_results: Sequence[RawGenerationResult],
        *,
        intent: CreativeIntent,
        output_dir: Path,
    ) -> FinalizedSetResult:
        """执行后处理几何收口并附加非阻塞像素观察报告。"""
        ...
