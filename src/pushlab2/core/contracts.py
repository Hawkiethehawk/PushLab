"""PushLab v2 核心不可变数据契约（Layer 0）。

所有模型均使用冻结 Pydantic v2 模型定义，确保跨阶段传输（尤其 Stage 3 -> Stage 4 的
``CreativeIntent``）不可被下游原地篡改。不包含任何品类名称、模型白名单、尺寸或 URL 硬编码。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SAFE_POSE_PROFILES: dict[str, str] = {
    "front_waist_up": "upright front-facing waist-up posture with relaxed shoulders and clear silhouette",
    "three_quarter_action": "balanced three-quarter framing capturing natural forward motion within safe margins",
    "over_shoulder_focus": "angled over-the-shoulder perspective drawing attention smoothly toward the key object",
    "top_down_hands": "clean overhead tabletop view showing natural hand interaction with unobstructed framing",
    "object_hero_solo": "centered hero prop arrangement on a tidy surface with zero distracting clutter",
    "side_profile_stride": "calm side-profile movement leaving clean breathing room along the opposite horizontal edge",
}

GeometryMode = Literal["exact_ratio", "safe_band_extract", "probe_pending"]
ExecutionTopology = Literal["master_then_parallel_3", "native_tool_session", "sequential_4"]
SlotRole = Literal["master", "derived_wide", "derived_narrow"]
CopyChannel = Literal["901", "902", "903"]
GateStatus = Literal["pending", "approved", "rejected", "skipped"]


def utc_now_iso() -> str:
    """返回标准 UTC ISO-8601 时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def canonical_json(payload: Any) -> str:
    """将任意可序列化对象编码为稳定有序的规范化 JSON 字符串。"""
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json")
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(data: str | bytes) -> str:
    """计算输入文本或字节的 SHA-256 十六进制摘要。"""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def compute_fingerprint(payload: Any, *, exclude_fields: frozenset[str] = frozenset({"fingerprint"})) -> str:
    """计算确定性 SHA-256 内容指纹。"""
    if isinstance(payload, BaseModel):
        data = payload.model_dump(mode="json", exclude=exclude_fields)
    elif isinstance(payload, dict):
        data = {k: v for k, v in payload.items() if k not in exclude_fields}
    else:
        data = payload
    return sha256_hex(canonical_json(data))


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


# ---------------------------------------------------------------------------
# 声明式配置契约（由 config/*.yaml 加载）
# ---------------------------------------------------------------------------


class ValuePillarSpec(_FrozenModel):
    pillar_id: str
    label: str
    summary: str
    angles: tuple[str, ...] = ()


class SceneSpec(_FrozenModel):
    scene_id: str
    label: str
    prompt_hint: str = ""
    lighting: str = ""


class CategorySpec(_FrozenModel):
    category_id: str
    display_name: str
    family: Literal["utility", "content", "lifestyle", "finance_reward", "game", "social", "productivity"]
    description: str
    monetization_mode: Literal["regular", "reward"] = "regular"
    is_game: bool = False
    allow_reward_copy: bool = False
    allow_cash_emoji: bool = False
    allowed_styles: tuple[str, ...] = ()
    default_styles: tuple[str, ...] = ()
    excluded_styles: tuple[str, ...] = ()
    brand_cta_hex: str = ""
    cta_palette: tuple[str, ...] = ()
    dual_world_mode: Literal["unified", "high_contrast_screen_vs_ambient"] = "unified"
    scenes: tuple[SceneSpec, ...] = ()
    gameplay_contract: dict[str, Any] = Field(default_factory=dict)
    forbidden_terms: tuple[str, ...] = ()
    value_pillars: tuple[ValuePillarSpec, ...] = ()
    default_cta_labels: dict[str, str] = Field(default_factory=dict)
    reference_keywords: tuple[str, ...] = ()
    safety_notes: tuple[str, ...] = ()
    cooldown_batches: int = Field(default=3, ge=0, le=50)
    enabled: bool = True


class RegionSpec(_FrozenModel):
    region_code: str
    language_code: str
    locale: str
    display_name: str
    cultural_tone: str = ""
    visual_notes: str = ""
    currency_symbol: str = ""
    is_fallback: bool = False
    enabled: bool = True


class RegionsConfig(_FrozenModel):
    schema_version: Literal[1] = 1
    fallback_region: str
    regions: tuple[RegionSpec, ...]


class StyleSpec(_FrozenModel):
    style_id: str
    display_name: str
    media_prefix: str
    palette_hint: str = ""
    texture_hint: str = ""
    backdrop_stage_hint: str = ""
    lighting_signature: str = ""
    wallpaper_contrast_strategy: str = ""
    photorealistic: bool = False
    game_only: bool = False
    enabled: bool = True


class StylesConfig(_FrozenModel):
    schema_version: Literal[1] = 1
    styles: tuple[StyleSpec, ...]


class CtaShapeSpec(_FrozenModel):
    shape_id: str
    display_name: str
    prompt_descriptor: str


class CtaMaterialSpec(_FrozenModel):
    material_id: str
    display_name: str
    prompt_descriptor: str


class GeometrySlotSpec(_FrozenModel):
    target_size: tuple[int, int]
    role: SlotRole
    width_pct_range: tuple[float, float] | None = None
    height_pct_range: tuple[float, float] | None = None
    right_inset_pct: float | None = None
    safe_margin_top_bottom_pct: float | None = None
    overlay_style: str | None = None
    prompt_descriptor: str = ""


class PromptBudgetSpec(_FrozenModel):
    recommended_max_chars: int = Field(ge=200)
    hard_max_chars: int = Field(ge=300)
    narrow_min_chars: int = Field(ge=50)
    wide_min_chars: int = Field(ge=50)

    @model_validator(mode="after")
    def _validate_bounds(self) -> PromptBudgetSpec:
        if self.recommended_max_chars > self.hard_max_chars:
            raise ValueError("recommended_max_chars 不能大于 hard_max_chars")
        if self.narrow_min_chars > self.hard_max_chars or self.wide_min_chars > self.hard_max_chars:
            raise ValueError("最小长度不能大于 hard_max_chars")
        return self


class CtaPresetsConfig(_FrozenModel):
    schema_version: Literal[1] = 1
    min_white_text_contrast: float = Field(ge=1.0, le=21.0)
    shapes: tuple[CtaShapeSpec, ...]
    materials: tuple[CtaMaterialSpec, ...]
    geometry_slots: dict[str, GeometrySlotSpec]
    prompt_budget: PromptBudgetSpec


class ProviderConfigSpec(_FrozenModel):
    provider_id: str
    display_name: str
    model_name: str
    protocol: str
    geometry_mode: GeometryMode
    execution_topology: ExecutionTopology
    max_calls_per_set: int = Field(ge=1, le=4)
    supported_sizes: dict[str, tuple[int, int]]
    fallback_safe_band_sizes: dict[str, tuple[int, int]] = Field(default_factory=dict)
    base_url_env: str = ""
    base_url_vault_ref: str = ""
    api_key_env: str = ""
    api_key_vault_ref: str = ""
    timeout_seconds: float = Field(default=120.0, ge=5.0, le=600.0)
    supports_custom_dimensions: bool = True
    supports_master_reference: bool = True
    enabled: bool = True


class ProvidersConfig(_FrozenModel):
    schema_version: Literal[1] = 1
    providers: tuple[ProviderConfigSpec, ...]


# ---------------------------------------------------------------------------
# Stage 1 & Stage 2：参考池与灵感信号
# ---------------------------------------------------------------------------


class FourElementEvidence(_FrozenModel):
    hook: str = ""
    visual_motif: str = ""
    proof_point: str = ""
    action_cue: str = ""


class ReferenceAppEvidence(_FrozenModel):
    app_id: str
    package_name: str = ""
    title: str
    store_url: str = ""
    region_code: str = ""
    rating: float | None = Field(default=None, ge=0.0, le=5.0)
    installs_label: str = ""
    summary: str = ""
    evidence: FourElementEvidence = Field(default_factory=FourElementEvidence)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ReferencePoolSnapshot(_FrozenModel):
    snapshot_id: str
    pool_id: str
    category_id: str
    region_code: str
    language_code: str
    monetization_mode: Literal["regular", "reward"] = "regular"
    master_reference_paths: tuple[str, ...] = ()
    apps: tuple[ReferenceAppEvidence, ...] = ()
    created_at: str = Field(default_factory=utc_now_iso)
    snapshot_hash: str = ""

    @property
    def fingerprint(self) -> str:
        return self.snapshot_hash

    def with_hash(self) -> ReferencePoolSnapshot:
        digest = compute_fingerprint(self, exclude_fields=frozenset({"snapshot_hash"}))
        return self.model_copy(update={"snapshot_hash": digest})


class PillarTrace(_FrozenModel):
    pillar_id: str
    label: str
    angle: str
    source_app_ids: tuple[str, ...] = ()
    signal_ids: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Stage 3：不可变 CreativeIntent（引擎无关核心契约）
# ---------------------------------------------------------------------------


class DualWorldSpec(_FrozenModel):
    primary_world: str
    contrast_world: str = ""
    setting_description: str
    lighting_mood: str
    color_palette: tuple[str, ...] = ()
    hero_subject: str
    supporting_props: tuple[str, ...] = ()
    pose_profile: str = "front_waist_up"
    camera_framing: str = ""
    subject_mode: str = ""
    background_stage: str = ""
    creative_source: str = "deterministic"


class DiversitySignature(_FrozenModel):
    style_id: str
    pillar_id: str
    scene_hash: str
    cta_shape_id: str
    cta_material_id: str
    palette_key: str
    pose_profile: str
    composition_tag: str = "balanced"


class Copy906Spec(_FrozenModel):
    """906 图片主视觉文案（D9：允许合理、合法的 Unicode Emoji）。"""

    headline: str = Field(min_length=1)
    subheadline: str = ""
    cta_label: str = Field(min_length=1)
    language_code: str = Field(min_length=2)
    notes: str = ""


class CopyPushItem(_FrozenModel):
    """901–903 文本推送文案（D9：奖励品类允许现金/金币及合法 Unicode Emoji）。"""

    channel: CopyChannel
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    language_code: str = Field(min_length=2)
    pillar_id: str = ""
    cta_hint: str = ""


class CreativeIntent(_FrozenModel):
    """Stage 3 -> Stage 4 的不可变引擎无关创意意图契约。"""

    intent_id: str
    batch_id: str
    set_index: int = Field(ge=1)
    category_id: str
    region_code: str
    language_code: str
    style_id: str
    pillar_trace: PillarTrace
    dual_world: DualWorldSpec
    diversity_signature: DiversitySignature
    copy_906: Copy906Spec
    copy_pushes: tuple[CopyPushItem, ...] = ()
    cta_shape_id: str
    cta_material_id: str
    cta_bg_hex: str = "#1E40AF"
    cta_text_hex: str = "#FFFFFF"
    inspiration_run_id: str = ""
    snapshot_id: str = ""
    snapshot_fingerprint: str = ""
    visual_cue: str = ""
    color_cue: str = ""
    hook_cue: str = ""
    wallpaper_dual_world: dict[str, Any] | None = None
    safety_tags: tuple[str, ...] = ()
    created_at: str = Field(default_factory=utc_now_iso)
    fingerprint: str = ""

    def compute_intent_fingerprint(self) -> str:
        return compute_fingerprint(self, exclude_fields=frozenset({"fingerprint"}))

    def with_fingerprint(self) -> CreativeIntent:
        return self.model_copy(update={"fingerprint": self.compute_intent_fingerprint()})

    def verify_fingerprint(self) -> bool:
        return bool(self.fingerprint) and self.fingerprint == self.compute_intent_fingerprint()


# ---------------------------------------------------------------------------
# Stage 4：Prompt 渲染、L1 校验与生图插件契约
# ---------------------------------------------------------------------------


class PromptSlot(_FrozenModel):
    spec_key: str
    role: SlotRole
    target_size: tuple[int, int]
    render_size: tuple[int, int]
    geometry_mode: GeometryMode


class RenderedPromptSpec(_FrozenModel):
    spec_key: str
    slot: PromptSlot
    prompt_text: str
    negative_guidance: str = ""
    char_count: int = Field(ge=0)
    references_master: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class RenderedPromptSet(_FrozenModel):
    intent_id: str
    provider_id: str
    specs: tuple[RenderedPromptSpec, ...]
    intent_fingerprint: str
    created_at: str = Field(default_factory=utc_now_iso)


class AutoRepairRecord(_FrozenModel):
    """生图前 L1 确定性自动修复记录（D8：最多 3 轮）。"""

    round_index: int = Field(ge=1, le=3)
    spec_key: str
    rule_id: str
    before_excerpt: str
    after_excerpt: str
    reason: str


class PromptL1Report(_FrozenModel):
    intent_id: str
    provider_id: str
    passed: bool
    blocking_issues: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    repairs: tuple[AutoRepairRecord, ...] = ()
    rounds_used: int = Field(default=0, ge=0, le=3)


class CanvasCapabilities(_FrozenModel):
    provider_id: str
    geometry_mode: GeometryMode
    supported_sizes: dict[str, tuple[int, int]]
    supports_custom_dimensions: bool
    supports_master_reference: bool
    max_calls_per_set: int = Field(ge=1, le=4)


class ProviderHealthReport(_FrozenModel):
    provider_id: str
    healthy: bool
    configured: bool
    status: Literal["ok", "missing_credentials", "probe_pending", "unreachable", "error"]
    message: str = ""
    checked_at: str = Field(default_factory=utc_now_iso)


class RawGenerationResult(_FrozenModel):
    run_id: str
    intent_id: str
    provider_id: str
    spec_key: str
    local_path: str
    mime_type: str = "image/png"
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    sha256: str
    remote_request_id: str = ""
    elapsed_ms: int = Field(default=0, ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# Stage 5：后处理、非阻塞像素检查与交付契约
# ---------------------------------------------------------------------------


class PixelObservation(_FrozenModel):
    """生图后像素级观察结果（D8：默认非阻塞 ``blocking=False``）。"""

    spec_key: str
    check_id: str
    passed: bool
    severity: Literal["info", "warn", "error"] = "info"
    blocking: bool = False
    metric_value: float | None = None
    threshold: str = ""
    message: str = ""


class FinalizedAsset(_FrozenModel):
    asset_id: str
    intent_id: str
    batch_id: str
    spec_key: str
    provider_id: str
    file_path: str
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    file_size_bytes: int = Field(ge=0)
    sha256: str
    observations: tuple[PixelObservation, ...] = ()
    created_at: str = Field(default_factory=utc_now_iso)


class FinalizedSetResult(_FrozenModel):
    intent_id: str
    batch_id: str
    provider_id: str
    assets: tuple[FinalizedAsset, ...] = ()
    observations: tuple[PixelObservation, ...] = ()
    all_blocking_ok: bool = True


class ExportManifest(_FrozenModel):
    batch_id: str
    export_dir: str
    format_list: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    manifest_hash: str = ""
    created_at: str = Field(default_factory=utc_now_iso)


class DeliveryBundle(_FrozenModel):
    batch_id: str
    category_id: str
    language_code: str
    provider_id: str
    sets: tuple[FinalizedSetResult, ...] = ()
    manifest: ExportManifest | None = None
    created_at: str = Field(default_factory=utc_now_iso)


# ---------------------------------------------------------------------------
# 编排、门禁与 CLI 输出契约
# ---------------------------------------------------------------------------


class BatchPlan(_FrozenModel):
    batch_id: str
    run_id: str
    category_id: str
    region_code: str
    language_code: str
    provider_id: str
    set_count: int = Field(ge=1, le=20)
    max_calls_per_set: int = Field(default=4, ge=1, le=4)
    estimated_total_calls: int = Field(ge=1)
    dry_run: bool = False
    created_at: str = Field(default_factory=utc_now_iso)


class Gate0Summary(_FrozenModel):
    batch_id: str
    risk_tier: Literal["low", "medium", "high"]
    status: GateStatus = "pending"
    provider_id: str
    estimated_calls: int = Field(ge=0)
    category_id: str
    language_code: str
    set_count: int = Field(ge=1)
    reasons: tuple[str, ...] = ()
    approved_by: str = ""
    approved_at: str = ""


class CliResult(_FrozenModel):
    ok: bool
    exit_code: int
    command: str
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    errors: tuple[str, ...] = ()
