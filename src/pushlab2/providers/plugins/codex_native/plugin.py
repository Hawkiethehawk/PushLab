"""Codex Native 生图供应商插件（Layer 3，洁净实现）。

设计原则：
- 直接从不可变 ``CreativeIntent`` 渲染原生单会话 4 图提示词，**零 Seedream 中间层、零正则剥离**；
- 宽图（``exact_625`` / ``exact_500``）强制单一连续无缝场景；壁纸类强化高对比度屏幕画面与柔和低饱和环境底幕的双世界对比；
- 窄图（``exact_265`` / ``exact_160``）直接采用原生 **3:1（2172×724）Safe-Band 坐标**，并由共享
  ``providers/geometry/safe_band.py`` 执行零畸变、零填充提取；
- 尊重 **D9**（保留 ``intent.copy_906`` 中的合法 Unicode Emoji）与 **D8**（审美观察恒 ``blocking=False``）；
- 严格通过 ``verify_upstream_binding(intent, snapshot)`` 阻断缺失 ``inspiration_run_id`` 或指纹失配的上游输入。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
from pathlib import Path
from typing import Any

from PIL import Image

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    SAFE_POSE_PROFILES,
    CanvasCapabilities,
    CategorySpec,
    CreativeIntent,
    CtaPresetsConfig,
    FinalizedAsset,
    FinalizedSetResult,
    PixelObservation,
    PromptSlot,
    ProviderConfigSpec,
    ProviderHealthReport,
    RawGenerationResult,
    ReferencePoolSnapshot,
    RenderedPromptSet,
    RenderedPromptSpec,
    StyleSpec,
)
from pushlab2.core.errors import UncertainDispatchError, ValidationBlockedError
from pushlab2.core.vault import Vault
from pushlab2.providers.base import (
    MASTER_SPEC_KEY,
    NARROW_SPEC_KEYS,
    STANDARD_SPEC_KEYS,
    TARGET_SIZES,
    WIDE_SPEC_KEYS,
    compute_file_sha256,
    get_master_reference_paths,
    make_asset_id,
    verify_upstream_binding,
)
from pushlab2.providers.geometry.exact_ratio import compute_aspect_drift_pct, finalize_exact_ratio
from pushlab2.providers.geometry.safe_band import extract_safe_band
from pushlab2.providers.prompt_specs import validate_prompt_set_for_model
from pushlab2.providers.plugins.codex_native.account_pool import (
    CodexAccountPool,
    NoAvailableCodexAccountError,
    discover_magpie_codex_accounts,
)
from pushlab2.providers.plugins.codex_native.runner import (
    CodexConversationResult,
    CodexNativeRunConfig,
    CodexNativeRunner,
)
from pushlab2.providers.plugins.codex_native.verifier import (
    MIN_NARROW_RAW_ASPECT_RATIO,
    verify_codex_delivery,
)

PROVIDER_ID = "codex_native"
NATIVE_3_TO_1_SIZE: tuple[int, int] = (2172, 724)
DEFAULT_MAX_ACCOUNT_SWITCHES = 3

# Codex Native 原生 3:1 (2172×724) 安全带契约
_NARROW_SAFE_BAND_SPEC: dict[str, dict[str, str]] = {
    "exact_265": {
        "band_y": "y=12%-88%",
        "cta_y": "y=31%-69%",
        "cta_w": "28%-35%W",
        "outer_safe": "top 0%-12% and bottom 88%-100%",
    },
    "exact_160": {
        "band_y": "y=31%-69%",
        "cta_y": "y=35%-65%",
        "cta_w": "34%-38%W",
        "outer_safe": "top 0%-30% and bottom 70%-100%",
    },
}


def _read_optional_field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    val = getattr(obj, name, None)
    if val is not None:
        return val
    extra = getattr(obj, "__pydantic_extra__", None)
    if isinstance(extra, Mapping):
        return extra.get(name, default)
    return default


def _is_wallpaper_dual_world(intent: CreativeIntent, category: CategorySpec | Any) -> bool:
    """判断当前意图是否需要壁纸双世界高对比度屏幕 vs 柔和环境底幕契约。"""
    if _read_optional_field(intent, "wallpaper_dual_world"):
        return True
    if _read_optional_field(category, "dual_world_mode") == "high_contrast_screen_vs_ambient":
        return True
    cat_id = str(getattr(intent, "category_id", "") or "").casefold()
    if "wallpaper" in cat_id:
        return True
    return False


def _resolve_style_descriptor(intent: CreativeIntent, style_spec: StyleSpec | None) -> str:
    if style_spec is not None:
        parts = [style_spec.media_prefix.strip()]
        if style_spec.palette_hint.strip():
            parts.append(f"palette: {style_spec.palette_hint.strip()}")
        if style_spec.texture_hint.strip():
            parts.append(f"texture: {style_spec.texture_hint.strip()}")
        return "; ".join(p for p in parts if p)
    return f"polished commercial illustration in style '{intent.style_id}'"


def _resolve_cta_descriptor(
    intent: CreativeIntent,
    cta_presets: CtaPresetsConfig | None,
) -> str:
    shape_desc = intent.cta_shape_id.replace("_", " ")
    material_desc = intent.cta_material_id.replace("_", " ")
    if cta_presets is not None:
        for shape in cta_presets.shapes:
            if shape.shape_id == intent.cta_shape_id:
                shape_desc = shape.prompt_descriptor
                break
        for mat in cta_presets.materials:
            if mat.material_id == intent.cta_material_id:
                material_desc = mat.prompt_descriptor
                break
    return (
        f"{shape_desc}; {material_desc}; solid high-contrast fill {intent.cta_bg_hex} "
        f"with crisp bold text color {intent.cta_text_hex}"
    )


_COMPETING_CTA_CUES: frozenset[str] = frozenset(
    {
        "open now",
        "play now",
        "download",
        "download now",
        "install",
        "install now",
        "start now",
        "click here",
        "tap now",
        "try now",
        "get now",
        "claim now",
        "explore",
        "view now",
        "peek now",
        "see new",
        "none",
    }
)


def _clean_hook_text(raw: str) -> str:
    cleaned = raw.replace("(live_4pillar)", "").replace("(evergreen_baseline)", "")
    cleaned = cleaned.replace("(LIVE_4PILLAR)", "").replace("(EVERGREEN_BASELINE)", "")
    return " ".join(cleaned.split()).strip(" .;,")


def _format_intent_cues(intent: CreativeIntent, *, skip_world_details: bool = False) -> list[str]:
    lines: list[str] = []
    dw = intent.dual_world
    pose_desc = SAFE_POSE_PROFILES.get(dw.pose_profile, dw.pose_profile.replace("_", " "))
    if not skip_world_details:
        lines.append(f"Primary world: {dw.primary_world}.")
        if dw.contrast_world:
            lines.append(f"Contrast world: {dw.contrast_world}.")
        lines.append(f"Setting: {dw.setting_description}.")
    lines.append(f"Lighting mood: {dw.lighting_mood}.")
    lines.append(f"Hero framing posture: {pose_desc}.")
    if dw.supporting_props:
        lines.append(f"Supporting props: {', '.join(dw.supporting_props)}.")
    if dw.color_palette:
        lines.append(f"Color palette: {', '.join(dw.color_palette)}.")

    camera_framing = str(_read_optional_field(dw, "camera_framing", "") or "").strip().replace("_", " ")
    subject_mode = str(_read_optional_field(dw, "subject_mode", "") or "").strip().replace("_", " ")
    bg_stage = str(_read_optional_field(dw, "background_stage", "") or "").strip()
    if camera_framing or subject_mode:
        bits = [b for b in (camera_framing and f"{camera_framing} framing", subject_mode) if b]
        lines.append(f"Framing & subject mode: {', '.join(bits)}.")
    if bg_stage and not skip_world_details:
        lines.append(f"Background stage: {bg_stage}.")
    color_cue = _clean_hook_text(str(_read_optional_field(intent, "color_cue", "") or ""))
    hook_cue = _clean_hook_text(str(_read_optional_field(intent, "hook_cue", "") or ""))
    dw_map = _read_optional_field(intent, "wallpaper_dual_world")
    contrast_note = str(dw_map.get("contrast_directive", "") if isinstance(dw_map, Mapping) else "")
    if color_cue and not (skip_world_details and contrast_note and color_cue.casefold() in contrast_note.casefold()):
        lines.append(f"Color contrast direction: {color_cue}.")
    cta_low = intent.copy_906.cta_label.strip().casefold()
    if hook_cue and hook_cue.casefold() not in _COMPETING_CTA_CUES and hook_cue.casefold() != cta_low:
        lines.append(f"Creative focus: {hook_cue}.")
    return lines


def _format_wallpaper_dual_world_rule(intent: CreativeIntent, spec_key: str = "exact_625") -> str:
    is_narrow = spec_key in NARROW_SPEC_KEYS
    if is_narrow:
        height_pct = "68%-76%" if spec_key == "exact_265" else "58%-64%"
        orientation_rule = (
            f"Device orientation for {spec_key}: horizontal landscape-oriented modern punch-hole smartphone (zero wide notch), "
            f"long edge parallel to canvas, scaled to {height_pct} of safe-band height with all four device corners cleanly inside "
            "margins; NEVER an upright tall portrait phone."
        )
    else:
        orientation_rule = (
            f"Device orientation for {spec_key}: sleek flagship portrait slim-bezel punch-hole smartphone (zero wide notch)."
        )

    explicit = _read_optional_field(intent, "wallpaper_dual_world")
    detail = ""
    if isinstance(explicit, Mapping):
        screen = str(
            explicit.get("inside_screen_desc")
            or explicit.get("screen_world")
            or explicit.get("inner")
            or ""
        ).strip()
        ambient = str(
            explicit.get("outside_ambient_desc")
            or explicit.get("ambient_backdrop")
            or explicit.get("outer")
            or ""
        ).strip()
        directive = str(explicit.get("contrast_directive") or "").strip()
        parts = []
        if screen:
            cleaned_screen = screen.replace("portrait smartphone", "smartphone") if is_narrow else screen
            parts.append(f"screen displays {cleaned_screen}")
        if ambient:
            parts.append(f"ambient backdrop shows {ambient}")
        if directive:
            parts.append(directive)
        detail = f" ({'; '.join(parts)})" if parts else ""
    elif isinstance(explicit, str) and explicit.strip():
        detail = f" ({explicit.strip()})"
    return (
        f"Dual-world wallpaper separation: {orientation_rule} Render crisp, vivid, high-contrast 4K glowing artwork "
        "strictly inside the hero display screen (clean artwork only — zero lock-screen clock, time, battery, "
        "signal, status-bar icons, or app chrome), contrasted distinctly against a rich, style-driven complementary "
        f"stage backdrop surrounding the device{detail}. Separate via complementary color temperature, depth bokeh, "
        "and crisp rim highlights—never drab gray desaturation."
    )


def _render_wide_slot_prompt(
    spec_key: str,
    target_size: tuple[int, int],
    intent: CreativeIntent,
    *,
    category: CategorySpec | Any,
    style_desc: str,
    cta_desc: str,
    is_wallpaper: bool,
) -> str:
    copy = intent.copy_906
    w, h = target_size
    parts = [
        f"[{spec_key} | native target {w}x{h}]",
        f"Style & media: {style_desc}.",
        *_format_intent_cues(intent, skip_world_details=is_wallpaper),
        (
            "Composition rule: single continuous seamless scene filling the entire canvas edge-to-edge "
            "with one unified focal hero and one main play/display area. Strictly NO split-screen, NO diptych, "
            "NO vertical dividing seam, and NO duplicate hero."
        ),
        (
            "Lighting & camera polish: crisp directional rim highlights, gentle shallow depth-of-field bokeh, "
            "and realistic surface reflections for high commercial finish."
        ),
    ]
    if is_wallpaper:
        parts.append(_format_wallpaper_dual_world_rule(intent, spec_key))
        parts.append(
            "UI placement lock: place the headline and CTA button strictly OUTSIDE the smartphone screen "
            "in the open styled graphic stage beside the device — never overlay titles or CTA buttons inside "
            "the wallpaper display. Preserve exact capitalization and add crisp rim separation."
        )
    if spec_key == "exact_500":
        parts.append(
            "Reframe cleanly from the exact_625 master world into the wider 975x500 aspect while preserving "
            "hero identity, lighting continuity, color harmony, headline legibility, and CTA prominence."
        )
    parts.append(
        f'Exact headline text ({intent.language_code}): "{copy.headline}". '
        f'Single CTA button label: "{copy.cta_label}".'
    )
    parts.append(f"CTA button styling: {cta_desc}. Keep generous breathing margins around all text.")
    return " ".join(parts)


def _render_narrow_slot_prompt(
    spec_key: str,
    render_size: tuple[int, int],
    target_size: tuple[int, int],
    intent: CreativeIntent,
    *,
    style_desc: str,
    cta_desc: str,
    is_wallpaper: bool,
) -> str:
    copy = intent.copy_906
    band = _NARROW_SAFE_BAND_SPEC[spec_key]
    rw, rh = render_size
    tw, th = target_size
    parts = [
        f"[{spec_key} | native 3:1 raw canvas {rw}x{rh} -> final safe-band extract {tw}x{th}]",
        f"Generate a true native 3:1 landscape PNG ({rw}x{rh}) with full-bleed continuous artwork; "
        "no letterbox bars, no solid borders, no black padding, no portrait 16:9 or 3:2 framing.",
        f"Style & media: {style_desc}.",
        *_format_intent_cues(intent, skip_world_details=is_wallpaper),
        (
            f"3:1 Safe-Band layout ({band['band_y']}): place all essential focal content inside the central "
            f"horizontal band {band['band_y']}. Outer zones ({band['outer_safe']}) contain only calm, "
            "seamlessly extendable ambient background with zero text and zero critical subjects."
        ),
    ]
    if is_wallpaper:
        parts.append(_format_wallpaper_dual_world_rule(intent, spec_key))

    if spec_key == "exact_160":
        parts.extend(
            [
                "Subject protection: keep any character's full head, crown, eyes, chin, and face completely "
                "inside y=31%-69% with comfortable clearance; keep all four corners of the horizontal landscape "
                "smartphone strictly within y=31%-69% so top and bottom edges never clip. "
                "Arrange action as one single horizontal strip moving left-to-right. NO tall portrait phone silhouette.",
                f"Single foreground UI CTA overlay: anchor one crisp button on the right side, vertically centered "
                f"at {band['cta_y']} and spanning {band['cta_w']} width (3% right inset), styled as {cta_desc}.",
                f'Text exclusivity: render ONLY the single CTA label "{copy.cta_label}" once inside the button. '
                "ZERO title, ZERO headline, ZERO subheadline, and ZERO standalone text anywhere outside the button. "
                "Keep the upper edge completely clean and free of cropped letters.",
            ]
        )
    else:
        parts.extend(
            [
                "Horizontal left-to-right flow: place the focal hero/scene cleanly on the left side and reserve "
                "a soft-focus unobstructed right zone for the foreground UI button. "
                "For device/wallpaper scenes, show a horizontal landscape-oriented smartphone, NEVER an upright tall portrait phone.",
                f"Single foreground UI CTA overlay: anchor one crisp button on the right side, vertically centered "
                f"at {band['cta_y']} and spanning {band['cta_w']} width (3% right inset), styled as {cta_desc}.",
                f'Text exclusivity (single_cta_only): render ONLY the single CTA label "{copy.cta_label}" once inside the button. '
                "ZERO title, ZERO headline, ZERO subheadline, and ZERO standalone text anywhere outside the button. "
                "Keep the upper edge completely clean and free of cropped letters.",
            ]
        )
    return " ".join(parts)


def build_native_session_prompt(
    specs: Sequence[RenderedPromptSpec],
    *,
    intent: CreativeIntent,
    master_reference_paths: Sequence[str] = (),
) -> str:
    """将 4 个已渲染槽位合成为单次 Codex Native 会话的完整执行提示词（零正则改写）。"""
    header_lines = [
        "Execute ONE cohesive image-generation session containing 4 independent native image tool calls.",
        f"Intent: {intent.intent_id} | Category: {intent.category_id} | Region: {intent.region_code} | "
        f"Language: {intent.language_code} | Pillar: {intent.pillar_trace.label} ({intent.pillar_trace.angle}).",
        "4-Spec Visual Identity Lock: ALL 4 images MUST depict the exact same hero wallpaper artwork theme/palette, "
        "the exact same ambient backdrop mood, the exact same subject presence (if device-only, zero people in ALL 4 specs), "
        "and the exact same CTA button shape, material, and fill color. Do NOT invent extra subtitles or category labels.",
        "Preserve every valid Unicode emoji verbatim as written in the copy labels.",
        "Save each untouched raw generated PNG directly into ./raw_sources/<spec_key>.png without resizing, "
        "padding, cropping, or adding borders. PushLab v2 handles exact-pixel finalization externally.",
    ]
    if master_reference_paths:
        header_lines.append(
            f"Reference images attached ({len(master_reference_paths)}): maintain world palette and brand cohesion "
            "without copying unrelated layouts or text."
        )
    sections = ["\n".join(header_lines)]
    for idx, spec in enumerate(specs, start=1):
        rw, rh = spec.slot.render_size
        sections.append(
            f"--- Call {idx}/4: {spec.spec_key} -> save raw PNG to raw_sources/{spec.spec_key}.png ({rw}x{rh}) ---\n"
            f"{spec.prompt_text}"
        )
    return "\n\n".join(sections)


def render_codex_native_prompt_set(
    intent: CreativeIntent,
    snapshot: ReferencePoolSnapshot,
    *,
    category: CategorySpec | Any = None,
    style_spec: StyleSpec | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    supported_sizes: Mapping[str, tuple[int, int]] | None = None,
) -> RenderedPromptSet:
    """直接从 ``CreativeIntent`` 渲染 Codex Native 4 槽位提示词集合（零正则剥离）。"""
    inspiration_run_id, snapshot_fp = verify_upstream_binding(intent, snapshot)
    sizes = dict(supported_sizes or {})
    is_wallpaper = _is_wallpaper_dual_world(intent, category)
    style_desc = _resolve_style_descriptor(intent, style_spec)
    cta_desc = _resolve_cta_descriptor(intent, cta_presets)
    ref_paths = get_master_reference_paths(snapshot)

    rendered_specs: list[RenderedPromptSpec] = []
    for spec_key in STANDARD_SPEC_KEYS:
        target_size = TARGET_SIZES[spec_key]
        if spec_key in NARROW_SPEC_KEYS:
            render_size = tuple(sizes.get(spec_key, NATIVE_3_TO_1_SIZE))
            role = "derived_narrow"
            text = _render_narrow_slot_prompt(
                spec_key,
                render_size,
                target_size,
                intent,
                style_desc=style_desc,
                cta_desc=cta_desc,
                is_wallpaper=is_wallpaper,
            )
            references_master = True
        else:
            render_size = tuple(sizes.get(spec_key, target_size))
            role = "master" if spec_key == MASTER_SPEC_KEY else "derived_wide"
            text = _render_wide_slot_prompt(
                spec_key,
                target_size,
                intent,
                category=category,
                style_desc=style_desc,
                cta_desc=cta_desc,
                is_wallpaper=is_wallpaper,
            )
            references_master = spec_key != MASTER_SPEC_KEY

        slot = PromptSlot(
            spec_key=spec_key,
            role=role,  # type: ignore[arg-type]
            target_size=target_size,
            render_size=(int(render_size[0]), int(render_size[1])),
            geometry_mode="safe_band_extract",
        )
        rendered_specs.append(
            RenderedPromptSpec(
                spec_key=spec_key,
                slot=slot,
                prompt_text=text,
                negative_guidance=(
                    "no split-screen, no diptych, no vertical seam, no duplicate hero, "
                    "no letterbox bars, no solid border padding"
                ),
                char_count=len(text),
                references_master=references_master,
                metadata={
                    "provider_id": PROVIDER_ID,
                    "inspiration_run_id": inspiration_run_id,
                    "snapshot_fingerprint": snapshot_fp,
                    "wallpaper_dual_world": is_wallpaper,
                    "native_safe_band_3_to_1": spec_key in NARROW_SPEC_KEYS,
                    "zero_regex_stripping": True,
                },
            )
        )

    session_prompt = build_native_session_prompt(
        rendered_specs,
        intent=intent,
        master_reference_paths=ref_paths,
    )
    enriched_specs = tuple(
        spec.model_copy(update={"metadata": {**spec.metadata, "session_prompt": session_prompt}})
        if spec.spec_key == MASTER_SPEC_KEY
        else spec
        for spec in rendered_specs
    )
    prompt_set = RenderedPromptSet(
        intent_id=intent.intent_id,
        provider_id=PROVIDER_ID,
        specs=enriched_specs,
        intent_fingerprint=intent.fingerprint,
    )
    norm_report = validate_prompt_set_for_model(prompt_set, intent, provider_id=PROVIDER_ID, category=category)
    if not norm_report.passed:
        raise ValidationBlockedError(
            f"Codex Native 提示词规范校验阻断: {'; '.join(norm_report.blocking_issues)}",
            details={"intent_id": intent.intent_id, "issues": list(norm_report.blocking_issues)},
        )
    validated_specs = tuple(
        spec.model_copy(update={"metadata": {**spec.metadata, "model_norm_validated": True, "prompt_profile": PROVIDER_ID}})
        for spec in prompt_set.specs
    )
    return prompt_set.model_copy(update={"specs": validated_specs})


def _read_image_size(path: Path) -> tuple[int, int]:
    with Image.open(path) as img:
        return int(img.size[0]), int(img.size[1])


def _resolve_raw_slot_paths(
    run_dir: Path,
    prompt_set: RenderedPromptSet,
    result: CodexConversationResult,
) -> dict[str, Path]:
    raw_dir = run_dir / "raw_sources"
    resolved: dict[str, Path] = {}
    for spec in prompt_set.specs:
        candidate = raw_dir / f"{spec.spec_key}.png"
        if candidate.is_file():
            resolved[spec.spec_key] = candidate.resolve()
    if len(resolved) == len(prompt_set.specs):
        return resolved

    # 兼容：若事件流中按命名返回了路径，尝试安全匹配未解析槽位
    for raw_path_str in result.trace.image_paths:
        path = Path(raw_path_str)
        if not path.is_absolute():
            path = run_dir / path
        if not path.is_file():
            continue
        stem = path.stem.casefold()
        for spec in prompt_set.specs:
            if spec.spec_key not in resolved and spec.spec_key.casefold() in stem:
                resolved[spec.spec_key] = path.resolve()
                break
    return resolved


def _ledger_reserve(
    ledger: Any,
    *,
    run_id: str,
    intent_id: str,
    spec_key: str,
    provider_id: str,
    request_fingerprint: str,
) -> Any:
    if hasattr(ledger, "reserve"):
        return ledger.reserve(
            run_id=run_id,
            intent_id=intent_id,
            spec_key=spec_key,
            provider_id=provider_id,
            request_fingerprint=request_fingerprint,
        )
    raise ValidationBlockedError("传入的 ledger 对象缺少 reserve() 方法")


def _ledger_mark(ledger: Any, handle: Any, status: str, **kwargs: Any) -> None:
    if status == "uncertain":
        method = getattr(ledger, "mark_unknown", None) or getattr(ledger, "mark_uncertain", None)
    else:
        method_name = {
            "submitted": "mark_submitted",
            "succeeded": "mark_succeeded",
            "failed": "mark_failed",
        }[status]
        method = getattr(ledger, method_name, None)
    if not callable(method):
        return
    try:
        method(handle, **kwargs)
    except TypeError:
        if status == "submitted":
            method(handle)
        elif status in {"failed", "uncertain"}:
            method(handle, error_message=str(kwargs.get("error_message", "")))
        else:
            method(handle)


def _default_provider_config() -> ProviderConfigSpec:
    return ProviderConfigSpec(
        provider_id=PROVIDER_ID,
        display_name="Codex Native Image",
        model_name="codex-native-image",
        protocol="codex_native_session",
        geometry_mode="safe_band_extract",
        execution_topology="native_tool_session",
        max_calls_per_set=4,
        supported_sizes={
            "exact_625": (970, 625),
            "exact_500": (975, 500),
            "exact_265": NATIVE_3_TO_1_SIZE,
            "exact_160": NATIVE_3_TO_1_SIZE,
        },
        timeout_seconds=180.0,
        supports_custom_dimensions=False,
        supports_master_reference=True,
        enabled=True,
    )


class CodexNativePlugin:
    """实现 ``ImageProviderPlugin`` 协议的洁净 Codex Native 供应商插件。"""

    provider_id: str = PROVIDER_ID

    def __init__(
        self,
        config: ProviderConfigSpec | None = None,
        *,
        runner: CodexNativeRunner | None = None,
        account_pool: CodexAccountPool | None = None,
        max_account_switches: int = DEFAULT_MAX_ACCOUNT_SWITCHES,
        aesthetic_inspector: Callable[[str, Path], Sequence[PixelObservation | Mapping[str, Any]]] | None = None,
    ) -> None:
        self.config: ProviderConfigSpec = config or _default_provider_config()
        self.runner: CodexNativeRunner = runner or CodexNativeRunner(
            CodexNativeRunConfig(
                model=self.config.model_name,
                timeout_seconds=self.config.timeout_seconds,
            )
        )
        self._account_pool = account_pool
        self.max_account_switches = max(0, int(max_account_switches))
        self.aesthetic_inspector = aesthetic_inspector

    @classmethod
    def from_config_loader(
        cls,
        config_loader: ConfigLoader,
        *,
        runner: CodexNativeRunner | None = None,
        account_pool: CodexAccountPool | None = None,
    ) -> CodexNativePlugin:
        return cls(
            config=config_loader.get_provider(PROVIDER_ID),
            runner=runner,
            account_pool=account_pool,
        )

    def _get_account_pool(self) -> CodexAccountPool:
        if self._account_pool is None:
            self._account_pool = CodexAccountPool(
                discover_magpie_codex_accounts(),
                default_discovery=False,
            )
        return self._account_pool

    def capabilities(self) -> CanvasCapabilities:
        return CanvasCapabilities(
            provider_id=self.provider_id,
            geometry_mode=self.config.geometry_mode,
            supported_sizes=dict(self.config.supported_sizes),
            supports_custom_dimensions=self.config.supports_custom_dimensions,
            supports_master_reference=self.config.supports_master_reference,
            max_calls_per_set=self.config.max_calls_per_set,
        )

    def health_check(self, *, vault: Vault | None = None) -> ProviderHealthReport:
        del vault
        status_info = self.runner.probe_cli_status()
        available = bool(status_info.get("available"))
        logged_in = bool(status_info.get("logged_in"))
        if available and logged_in:
            return ProviderHealthReport(
                provider_id=self.provider_id,
                healthy=True,
                configured=True,
                status="ok",
                message=f"Codex CLI 可用（{status_info.get('cli_version', '')}）",
            )
        if available:
            pool = self._get_account_pool()
            if pool.available_count() > 0:
                return ProviderHealthReport(
                    provider_id=self.provider_id,
                    healthy=True,
                    configured=True,
                    status="ok",
                    message=f"Codex CLI 可用，Magpie 账号池可用数={pool.available_count()}",
                )
            return ProviderHealthReport(
                provider_id=self.provider_id,
                healthy=False,
                configured=False,
                status="missing_credentials",
                message="Codex CLI 可用但未检测到已登录或可用 Magpie 账号",
            )
        return ProviderHealthReport(
            provider_id=self.provider_id,
            healthy=False,
            configured=False,
            status="unreachable",
            message="本机未检测到可用 Codex CLI",
        )

    def render_prompts(
        self,
        intent: CreativeIntent,
        snapshot: ReferencePoolSnapshot,
        *,
        category: CategorySpec | Any = None,
        style_spec: StyleSpec | None = None,
        cta_presets: CtaPresetsConfig | None = None,
    ) -> RenderedPromptSet:
        return render_codex_native_prompt_set(
            intent,
            snapshot,
            category=category,
            style_spec=style_spec,
            cta_presets=cta_presets,
            supported_sizes=self.config.supported_sizes,
        )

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
        del vault
        if intent is not None or snapshot is not None:
            verify_upstream_binding(intent, snapshot)
        if len(prompt_set.specs) > self.config.max_calls_per_set or len(prompt_set.specs) > 4:
            raise ValidationBlockedError(
                f"Codex Native 单套槽位数超出上限（{len(prompt_set.specs)} > {min(4, self.config.max_calls_per_set)}）"
            )
        if not prompt_set.specs:
            raise ValidationBlockedError("prompt_set 不包含任何可执行的槽位")

        out_root = Path(output_dir).expanduser().resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        (out_root / "raw_sources").mkdir(parents=True, exist_ok=True)

        # 构建单会话完整提示词
        master_spec = next((s for s in prompt_set.specs if s.spec_key == MASTER_SPEC_KEY), prompt_set.specs[0])
        session_prompt = str(master_spec.metadata.get("session_prompt") or "").strip()
        if not session_prompt:
            session_prompt = "\n\n".join(
                f"--- {s.spec_key} -> raw_sources/{s.spec_key}.png ---\n{s.prompt_text}"
                for s in prompt_set.specs
            )

        # 账本原子占位（<=4 槽位，先占位再外发）
        handles: dict[str, Any] = {}
        for spec in prompt_set.specs:
            handles[spec.spec_key] = _ledger_reserve(
                ledger,
                run_id=run_id,
                intent_id=prompt_set.intent_id,
                spec_key=spec.spec_key,
                provider_id=self.provider_id,
                request_fingerprint=prompt_set.intent_fingerprint,
            )

        pool = self._get_account_pool()
        excluded_ids: set[str] = set()
        result: CodexConversationResult | None = None
        refs = [str(Path(p)) for p in master_reference_paths if str(p).strip()]

        for attempt in range(self.max_account_switches + 1):
            try:
                lease = pool.acquire(exclude_account_ids=excluded_ids)
            except NoAvailableCodexAccountError as exc:
                for handle in handles.values():
                    _ledger_mark(ledger, handle, "failed", error_message=str(exc))
                raise ValidationBlockedError(f"无可用 Codex 账号: {exc}") from exc

            if attempt == 0:
                for handle in handles.values():
                    _ledger_mark(ledger, handle, "submitted")

            result = self.runner.run_single_set(
                set_id=prompt_set.intent_id,
                prompt_text=session_prompt,
                run_dir=out_root,
                reference_images=refs,
                account_lease=lease,
            )

            if result.quota_exhausted:
                pool.mark_quota_exhausted(lease, retry_after_seconds=result.retry_after_seconds)
                excluded_ids.add(lease.account_id)
                continue

            pool.release(lease, success=result.succeeded)
            break

        if result is None:
            for handle in handles.values():
                _ledger_mark(ledger, handle, "failed", error_message="未获得有效会话执行结果")
            raise ValidationBlockedError("Codex Native 会话未执行")

        if result.uncertain:
            for handle in handles.values():
                _ledger_mark(ledger, handle, "uncertain", error_message=result.error)
            raise UncertainDispatchError(
                result.error or "Codex Native 会话超时，禁止自动重放",
                details={"run_id": run_id, "intent_id": prompt_set.intent_id},
            )

        if not result.succeeded:
            for handle in handles.values():
                _ledger_mark(ledger, handle, "failed", error_message=result.error)
            raise ValidationBlockedError(
                result.error or "Codex Native 会话失败",
                details={"run_id": run_id, "intent_id": prompt_set.intent_id},
            )

        raw_map = _resolve_raw_slot_paths(out_root, prompt_set, result)
        if set(raw_map.keys()) != {s.spec_key for s in prompt_set.specs}:
            missing = sorted({s.spec_key for s in prompt_set.specs} - set(raw_map.keys()))
            err_msg = f"Codex Native 会话未产出完整 4 张原生源图，缺失: {missing}"
            for handle in handles.values():
                _ledger_mark(ledger, handle, "failed", error_message=err_msg)
            raise ValidationBlockedError(err_msg)

        raw_results: list[RawGenerationResult] = []
        for spec in prompt_set.specs:
            path = raw_map[spec.spec_key]
            w, h = _read_image_size(path)
            digest = compute_file_sha256(path)
            _ledger_mark(
                ledger,
                handles[spec.spec_key],
                "succeeded",
                remote_request_id=result.thread_id or "",
            )
            raw_results.append(
                RawGenerationResult(
                    run_id=run_id,
                    intent_id=prompt_set.intent_id,
                    provider_id=self.provider_id,
                    spec_key=spec.spec_key,
                    local_path=str(path),
                    mime_type="image/png",
                    width=w,
                    height=h,
                    sha256=digest,
                    remote_request_id=result.thread_id or "",
                    metadata={
                        "account_alias": result.account_alias,
                        "thread_id": result.thread_id or "",
                        "raw_aspect_ratio": round(w / h, 4) if h else 0.0,
                        "events_path": result.events_path,
                    },
                )
            )
        return raw_results

    def finalize_set(
        self,
        raw_results: Sequence[RawGenerationResult],
        *,
        intent: CreativeIntent,
        output_dir: Path,
    ) -> FinalizedSetResult:
        out_root = Path(output_dir).expanduser().resolve()
        delivered_dir = out_root / "delivered"
        delivered_dir.mkdir(parents=True, exist_ok=True)

        raw_sources: dict[str, Path] = {}
        delivered_files: dict[str, Path] = {}
        crop_observations: dict[str, list[PixelObservation]] = {}
        safe_band_covered: dict[str, bool] = {}

        for raw in raw_results:
            spec_key = raw.spec_key
            if spec_key not in TARGET_SIZES:
                raise ValidationBlockedError(f"未知的交付规格键: {spec_key}")
            target_size = TARGET_SIZES[spec_key]
            raw_path = Path(raw.local_path).expanduser().resolve()
            dest_path = delivered_dir / f"{spec_key}.png"
            raw_sources[spec_key] = raw_path
            delivered_files[spec_key] = dest_path

            if not raw_path.is_file():
                crop_observations[spec_key] = []
                continue

            if spec_key in NARROW_SPEC_KEYS:
                extraction = extract_safe_band(
                    raw_path,
                    target_size,
                    spec_key=spec_key,
                    output_path=dest_path,
                    min_raw_aspect_ratio=MIN_NARROW_RAW_ASPECT_RATIO,
                )
                crop_observations[spec_key] = list(extraction.observations)
                safe_band_covered[spec_key] = extraction.raw_aspect_ratio >= MIN_NARROW_RAW_ASPECT_RATIO
            else:
                drift = compute_aspect_drift_pct((raw.width, raw.height), target_size)
                if drift <= 2.5:
                    exact = finalize_exact_ratio(
                        raw_path,
                        target_size,
                        spec_key=spec_key,
                        output_path=dest_path,
                    )
                    crop_observations[spec_key] = list(exact.observations)
                else:
                    extraction = extract_safe_band(
                        raw_path,
                        target_size,
                        spec_key=spec_key,
                        output_path=dest_path,
                    )
                    crop_observations[spec_key] = list(extraction.observations)

        report = verify_codex_delivery(
            raw_sources=raw_sources,
            delivered_files=delivered_files,
            expected_sizes=TARGET_SIZES,
            min_narrow_raw_aspect_ratio=MIN_NARROW_RAW_ASPECT_RATIO,
            safe_band_covered=safe_band_covered,
            aesthetic_inspector=self.aesthetic_inspector,
        )

        # 合并物理完整性校验 + Safe-Band / 压缩预算 / 审美非阻塞观察
        all_obs: list[PixelObservation] = list(report.observations)
        per_spec_obs: dict[str, list[PixelObservation]] = {k: [] for k in TARGET_SIZES}
        for obs in report.observations:
            if obs.spec_key in per_spec_obs:
                per_spec_obs[obs.spec_key].append(obs)
        for spec_key, extra_obs in crop_observations.items():
            per_spec_obs.setdefault(spec_key, []).extend(extra_obs)
            all_obs.extend(extra_obs)

        assets: list[FinalizedAsset] = []
        for spec_key in STANDARD_SPEC_KEYS:
            path = delivered_files.get(spec_key)
            if path is None or not path.is_file():
                continue
            w, h = _read_image_size(path)
            assets.append(
                FinalizedAsset(
                    asset_id=make_asset_id(intent.batch_id, intent.intent_id, spec_key),
                    intent_id=intent.intent_id,
                    batch_id=intent.batch_id,
                    spec_key=spec_key,
                    provider_id=self.provider_id,
                    file_path=str(path),
                    width=w,
                    height=h,
                    file_size_bytes=int(path.stat().st_size),
                    sha256=report.delivered_sha256.get(spec_key) or compute_file_sha256(path),
                    observations=tuple(per_spec_obs.get(spec_key, ())),
                )
            )

        manifest_payload = {
            "provider_id": self.provider_id,
            "intent_id": intent.intent_id,
            "batch_id": intent.batch_id,
            "passed": report.passed,
            "errors": report.errors,
            "warnings": report.warnings,
            "per_spec": report.per_spec,
        }
        (out_root / "delivery_manifest.json").write_text(
            json.dumps(manifest_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        return FinalizedSetResult(
            intent_id=intent.intent_id,
            batch_id=intent.batch_id,
            provider_id=self.provider_id,
            assets=tuple(assets),
            observations=tuple(all_obs),
            all_blocking_ok=report.passed,
        )


def build_plugin(config: ProviderConfigSpec | None = None, **kwargs: Any) -> CodexNativePlugin:
    """供 ``ProviderRegistry`` 动态加载的插件工厂。"""
    return CodexNativePlugin(config=config, **kwargs)


__all__ = [
    "NATIVE_3_TO_1_SIZE",
    "PROVIDER_ID",
    "CodexNativePlugin",
    "build_native_session_prompt",
    "build_plugin",
    "render_codex_native_prompt_set",
]
