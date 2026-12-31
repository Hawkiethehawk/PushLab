"""分模型提示词工程渲染器与模型规范校验器（Layer 3）。

设计目标：
- 上游 Stage 3 输出引擎无关的不可变 ``CreativeIntent``；
- Stage 4 按每个生图模型的真实特性与字符预算独立渲染：
  - ``nano_banana_3``：5 段式商业美术导演自然英文散文（2200/2600 预算，零机器键名）；
  - ``seedream55``：高密度零冗余自然短句（1050/1425 预算，零重复与零跨品类污染）；
  - ``gpt_image_26``：Safe-Band 精确垂直安全带分层渲染（1650/2000 预算，永不截断 Ref 1 一致性）；
  - ``codex_native``：原生单会话 4 图规范档案（3600/4500 预算）；
- ``validate_prompt_set_for_model`` 在发往远端之前做确定性规范校验（长度、机器标签泄露、
  悬垂截断、重复句、引号文案完整性、壁纸方向/屏外排版锁、非 CJK 语言汉字泄露、D9 Emoji 保真）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any

from pushlab2.core.contracts import (
    AutoRepairRecord,
    CategorySpec,
    CtaPresetsConfig,
    GeometryMode,
    PromptL1Report,
    PromptSlot,
    RenderedPromptSet,
    RenderedPromptSpec,
    StyleSpec,
)
from pushlab2.core.emoji_utils import extract_emojis
from pushlab2.providers.base import (
    MASTER_SPEC_KEY,
    NARROW_SPEC_KEYS,
    STANDARD_SPEC_KEYS,
    TARGET_SIZES,
    WIDE_SPEC_KEYS,
    verify_upstream_binding,
)
from pushlab2.providers.prompt_slots import (
    _clean_whitespace,
    _extract_copy,
    _extract_cta_descriptors,
    _extract_style_media,
    _extract_visual_color_hook,
    _get_category_id,
    _is_competing_cta_cue,
    _is_retail_or_bakery_category,
    _is_wallpaper_intent,
    _read_attr,
    _strip_internal_enum_tags,
    compile_prompt_set,
)


@dataclass(frozen=True)
class ModelPromptProfile:
    provider_id: str
    min_chars: int
    recommended_max_chars: int
    hard_max_chars: int
    style_mode: str


MODEL_PROMPT_PROFILES: dict[str, ModelPromptProfile] = {
    "nano_banana_3": ModelPromptProfile(
        provider_id="nano_banana_3",
        min_chars=450,
        recommended_max_chars=2050,
        hard_max_chars=2350,
        style_mode="commercial_art_director_prose",
    ),
    "seedream55": ModelPromptProfile(
        provider_id="seedream55",
        min_chars=380,
        recommended_max_chars=1050,
        hard_max_chars=1425,
        style_mode="dense_natural_clauses",
    ),
    "gpt_image_26": ModelPromptProfile(
        provider_id="gpt_image_26",
        min_chars=450,
        recommended_max_chars=1850,
        hard_max_chars=2250,
        style_mode="safe_band_layered_prose",
    ),
    "codex_native": ModelPromptProfile(
        provider_id="codex_native",
        min_chars=550,
        recommended_max_chars=3600,
        hard_max_chars=4500,
        style_mode="native_session_4_image",
    ),
}

_BANNED_MACHINE_TOKENS: tuple[str, ...] = (
    "visual_cue:",
    "color_cue:",
    "hook_cue:",
    "live_4pillar",
    "evergreen_baseline",
    "wide_continuous_guard:",
    "cta_placement:",
    "foreground_ui_pill_overlay",
    "single_cta_inside_button_only",
    "top_edge_clear",
)

_DANGLING_END_RE = re.compile(
    r"\b(?:the|a|an|of|to|in|on|with|and|or|for|by|over|vs)\.\s*$",
    re.IGNORECASE,
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_WALLPAPER_MATCH_RE = re.compile(
    r"\bmatch\s+(?:the\s+)?(?:world|theme|palette|mood|colors?|atmosphere)(?:\s+inside(?:\s+and\s+outside|\s*/\s*outside)?)?\b",
    re.IGNORECASE,
)
_SHELF_LEAK_RE = re.compile(r"\b(?:shelves|shelf|bakery shelves|display shelves|grocery aisle)\b", re.IGNORECASE)

# GPT Image 2.6（3:2 / 21:9）裁切安全垂直带，与 geometry/safe_band.py 居中裁切数学严格对齐
_GPT_SAFE_BAND_RULES: dict[str, dict[str, str]] = {
    "exact_625": {
        "band": "y=6%–94%",
        "bleed": "top 0%–6% and bottom 94%–100%",
        "canvas_label": "3:2 master canvas (1536x1024 -> 970x625)",
    },
    "exact_500": {
        "band": "y=15%–85%",
        "bleed": "top 0%–15% and bottom 85%–100%",
        "canvas_label": "3:2 canvas cropped vertically to 975x500",
    },
    "exact_265": {
        "band": "y=22%–78%",
        "bleed": "top 0%–20% and bottom 80%–100%",
        "canvas_label": "21:9 ultra-wide canvas cropped to 970x265",
    },
    "exact_160": {
        "band": "y=33%–67%",
        "bleed": "top 0%–30% and bottom 70%–100%",
        "canvas_label": "21:9 ultra-wide canvas cropped tightly to 970x160",
    },
}


def get_model_prompt_profile(provider_id: str) -> ModelPromptProfile:
    key = provider_id.strip().lower()
    return MODEL_PROMPT_PROFILES.get(key) or ModelPromptProfile(
        provider_id=key or "generic",
        min_chars=300,
        recommended_max_chars=1600,
        hard_max_chars=2600,
        style_mode="generic_natural",
    )


def _extract_wallpaper_parts(intent: Any) -> tuple[str, str, str]:
    custom = _read_attr(intent, "wallpaper_dual_world")
    if isinstance(custom, Mapping):
        inner = str(
            custom.get("inside_screen_desc")
            or custom.get("screen_world")
            or custom.get("inner")
            or ""
        ).strip()
        outer = str(
            custom.get("outside_ambient_desc")
            or custom.get("ambient_backdrop")
            or custom.get("outer")
            or ""
        ).strip()
        contrast = str(custom.get("contrast_directive") or "").strip()
        return inner, outer, contrast
    if isinstance(custom, str) and custom.strip():
        return custom.strip(), "complementary style-driven commercial graphic stage", ""
    return (
        "vivid 4K ultra-sharp luminous artwork",
        "complementary style-driven commercial graphic stage",
        "",
    )


def _extract_framing_and_stage(intent: Any, style_spec: StyleSpec | None) -> tuple[str, str, str, str, str]:
    dual = _read_attr(intent, "dual_world")
    sig = _read_attr(intent, "diversity_signature")
    camera_framing = str(_read_attr(dual, "camera_framing", "") or "").strip().replace("_", " ")
    subject_mode = str(_read_attr(dual, "subject_mode", "") or "").strip().replace("_", " ")
    palette_key = str(_read_attr(sig, "palette_key", "") or "").strip()
    bg_stage = str(_read_attr(dual, "background_stage", "") or "").strip()
    if not bg_stage and style_spec is not None and style_spec.backdrop_stage_hint.strip():
        bg_stage = style_spec.backdrop_stage_hint.strip()
    lighting_sig = str(style_spec.lighting_signature if style_spec is not None else "").strip()
    return camera_framing, subject_mode, palette_key, bg_stage, lighting_sig


def _clean_screen_art_for_orientation(text: str, *, is_narrow: bool) -> str:
    cleaned = str(text or "").strip().rstrip(".,;")
    if is_narrow:
        cleaned = re.sub(
            r"\b(?:portrait|upright)\s+(?:slim-bezel\s+)?smartphone(?:\s+screen)?\b",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(r"\bdisplayed inside a sleek flagship\b", "", cleaned, flags=re.IGNORECASE)
    return _clean_whitespace(cleaned).strip(" ,.;") or "vivid 4K ultra-sharp glowing artwork"


def _truncate_clause(text: str, max_chars: int) -> str:
    cleaned = _clean_whitespace(text).strip(" ,.;")
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars]
    # Prefer cutting at sentence or clause boundary so we never leave dangling prepositions
    for sep in (". ", "; ", ", "):
        pos = cut.rfind(sep)
        if pos >= int(max_chars * 0.55):
            return cut[:pos].strip(" ,.;")
    sp = cut.rfind(" ")
    if sp >= int(max_chars * 0.65):
        cut = cut[:sp]
    cut = cut.strip(" ,.;")
    return re.sub(r"\s+(?:the|a|an|of|to|in|on|with|and|or|for|by|over|vs|from|into|under|beneath)$", "", cut, flags=re.IGNORECASE).strip(" ,.;")


def _polish_wallpaper_screen_art(text: str, *, is_narrow: bool, max_chars: int = 150) -> str:
    cleaned = _clean_screen_art_for_orientation(text, is_narrow=is_narrow)
    cleaned = re.sub(r"^(?:vivid\s+)?(?:4K\s+)?inside\s+the\s+screen,?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(?:vivid\s+)?(?:4K\s+)?(?:a|an)\s+4K\s+", "a ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:vivid\s+)?4K\s+(?:a\s+)?4K\b", "4K", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"^(?:vivid\s+)+", "", cleaned, flags=re.IGNORECASE)
    cleaned = _truncate_clause(cleaned, max_chars)
    if not cleaned:
        return "vivid 4K ultra-sharp glowing artwork"
    if not re.match(r"^(?:vivid\s+)?4K\b", cleaned, flags=re.IGNORECASE):
        if re.match(r"^(?:a|an|the)\s+", cleaned, flags=re.IGNORECASE):
            return f"vivid 4K artwork: {cleaned}"
        return f"vivid 4K {cleaned}"
    return cleaned


def _polish_wallpaper_stage_bg(text: str, *, max_chars: int = 175) -> str:
    cleaned = _clean_whitespace(text).strip(" ,.;")
    # Strip accidental portrait/phone phrasing leaked into background_stage (critical on narrow landscape specs)
    cleaned = re.sub(
        r"^(?:a\s+)?(?:tight,?\s*)?(?:tilted\s+)?(?:portrait\s+)?(?:smartphone|phone)\s+(?:close-?up\s+)?(?:cuts\s+across|sits\s+(?:on|in|against)|rests\s+on|floats\s+(?:on|in|over)|frames?)\s+",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\b(?:close-?up|tilted|upright)\s+(?:smart)?phone\b", "focal hero", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\.\s*;\s*", "; ", cleaned)
    return _truncate_clause(cleaned, max_chars) or "rich complementary style-driven commercial stage"


def _polish_contrast_note(text: str, *, max_chars: int = 140) -> str:
    cleaned = _clean_whitespace(text).strip(" ,.;")
    cleaned = re.sub(r"\.\s*;\s*", "; ", cleaned)
    cleaned = re.sub(r";\s*;", "; ", cleaned)
    cleaned = cleaned.replace("frame the phone", "frame the hero")
    return _truncate_clause(cleaned, max_chars)


def _strip_style_details(style_spec: StyleSpec | None) -> tuple[str, str]:
    if style_spec is None:
        return "", ""
    return style_spec.palette_hint.strip(), style_spec.texture_hint.strip()


def _attach_validation_metadata(prompt_set: RenderedPromptSet, report: PromptL1Report, provider_id: str) -> RenderedPromptSet:
    updated_specs = tuple(
        spec.model_copy(
            update={
                "metadata": {
                    **spec.metadata,
                    "model_norm_validated": report.passed,
                    "prompt_profile": provider_id,
                }
            }
        )
        for spec in prompt_set.specs
    )
    return prompt_set.model_copy(update={"specs": updated_specs})


def _strip_quoted_segments(text: str, quoted_values: Sequence[str]) -> str:
    masked = text
    for val in quoted_values:
        if val:
            masked = masked.replace(f'"{val}"', "")
    return masked


def _has_consecutive_duplicate_sentences(text: str) -> str | None:
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    prev_norm = ""
    for part in parts:
        norm = re.sub(r"\s+", " ", part.lower()).strip(" .!?")
        if len(norm) >= 24 and norm == prev_norm:
            return part[:60]
        prev_norm = norm
    return None


def validate_prompt_set_for_model(
    prompt_set: RenderedPromptSet,
    intent: Any,
    *,
    provider_id: str,
    category: CategorySpec | Any = None,
) -> PromptL1Report:
    """发图前确定性模型规范校验（零成本、全字段核验）。"""
    profile = get_model_prompt_profile(provider_id)
    headline, cta_label = _extract_copy(intent)
    category_id = _get_category_id(intent, category)
    is_wallpaper = _is_wallpaper_intent(intent, category, category_id)
    is_retail = _is_retail_or_bakery_category(category_id)
    lang = str(_read_attr(intent, "language_code", "EN") or "EN").upper()

    blocking: list[str] = []
    warnings: list[str] = []

    for spec in prompt_set.specs:
        txt = spec.prompt_text
        low = txt.lower()
        key = spec.spec_key
        is_narrow = key in NARROW_SPEC_KEYS
        is_wide = key in WIDE_SPEC_KEYS

        if spec.char_count != len(txt):
            blocking.append(f"{key}: char_count({spec.char_count}) != len(prompt_text)({len(txt)})")

        if len(txt) < profile.min_chars:
            blocking.append(f"{key}: 提示词过短 ({len(txt)} < {profile.min_chars})")
        elif len(txt) > profile.hard_max_chars:
            blocking.append(f"{key}: 提示词超模型硬上限 ({len(txt)} > {profile.hard_max_chars})")
        elif len(txt) > profile.recommended_max_chars:
            warnings.append(f"{key}: 字符数 {len(txt)} 超过推荐值 {profile.recommended_max_chars}")

        for tok in _BANNED_MACHINE_TOKENS:
            if tok.lower() in low:
                blocking.append(f"{key}: 检测到泄露的内部机器标签 '{tok}'")

        if _DANGLING_END_RE.search(txt):
            blocking.append(f"{key}: 提示词末尾疑似截断残句 ('{txt[-28:]}')")

        dup = _has_consecutive_duplicate_sentences(txt)
        if dup:
            blocking.append(f"{key}: 检测到连续重复句子 ('{dup}')")

        if f'"{cta_label}"' not in txt:
            blocking.append(f"{key}: 缺少带引号的精确 CTA 文案 '\"{cta_label}\"'")

        if is_wide and headline and f'"{headline}"' not in txt:
            blocking.append(f"{key}: 宽图缺少带引号的精确主标题 '\"{headline}\"'")
        if is_narrow and headline and f'"{headline}"' in txt:
            blocking.append(f"{key}: 窄图严禁包含主标题 '\"{headline}\"'")

        # D9: 校验合法 Unicode Emoji 完整保留
        for emo in extract_emojis(cta_label):
            if emo not in txt:
                blocking.append(f"{key}: CTA 合法 Emoji '{emo}' 丢失")
        if is_wide and headline:
            for emo in extract_emojis(headline):
                if emo not in txt:
                    blocking.append(f"{key}: 主标题合法 Emoji '{emo}' 丢失")

        if is_wallpaper:
            if _WALLPAPER_MATCH_RE.search(txt):
                blocking.append(f"{key}: 壁纸提示词存在矛盾 match inside/outside 表述")
            if is_wide:
                if "portrait" not in low or "smartphone" not in low:
                    blocking.append(f"{key}: 壁纸宽图缺少 portrait smartphone 方向锁")
                if "outside" not in low or "screen" not in low:
                    blocking.append(f"{key}: 壁纸宽图缺少标题/按钮置于手机屏外的硬规则")
            if is_narrow:
                if "horizontal landscape-oriented" not in low or "smartphone" not in low:
                    blocking.append(f"{key}: 壁纸窄图缺少 horizontal landscape smartphone 方向锁")
                if "never an upright tall portrait phone" not in low:
                    blocking.append(f"{key}: 壁纸窄图缺少禁止竖屏手机硬规则")

        if not is_retail and _SHELF_LEAK_RE.search(txt):
            blocking.append(f"{key}: 非零售/烘焙品类出现跨品类污染词 shelves")

        if lang not in {"JA", "ZH"}:
            unquoted = _strip_quoted_segments(txt, (headline, cta_label))
            if _CJK_RE.search(unquoted):
                blocking.append(f"{key}: 非中文/日文提示词引号外泄露 CJK 字符")

        if spec.references_master and "ref" not in low and "master" not in low and "exact_625" not in low:
            warnings.append(f"{key}: 衍生图未显式声明 Ref 1 / 母图一致性约束")

    return PromptL1Report(
        intent_id=prompt_set.intent_id,
        provider_id=provider_id,
        passed=len(blocking) == 0,
        blocking_issues=tuple(blocking),
        warnings=tuple(warnings),
    )


def render_nano_banana_prompt_set(
    intent: Any,
    snapshot: Any,
    *,
    category: CategorySpec | Any = None,
    target_sizes: Mapping[str, tuple[int, int]] | None = None,
    render_sizes: Mapping[str, tuple[int, int]] | None = None,
    geometry_mode: GeometryMode = "exact_ratio",
    style_spec: StyleSpec | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    provider_id: str = "nano_banana_3",
    spec_keys: Sequence[str] = STANDARD_SPEC_KEYS,
) -> tuple[RenderedPromptSet, PromptL1Report]:
    """Nano Banana 3 专属 5 段式商业美术导演自然英文提示词渲染器。"""
    inspiration_run_id, snapshot_fp = verify_upstream_binding(intent, snapshot)
    profile = get_model_prompt_profile(provider_id)
    category_id = _get_category_id(intent, category)
    is_wallpaper = _is_wallpaper_intent(intent, category, category_id)
    style_media = _extract_style_media(intent, style_spec)
    palette_hint, texture_hint = _strip_style_details(style_spec)
    visual_cue, color_cue, hook_cue = _extract_visual_color_hook(intent)
    clean_color = _strip_internal_enum_tags(color_cue)
    clean_hook = _strip_internal_enum_tags(hook_cue)
    headline, cta_label = _extract_copy(intent)
    shape_desc, material_desc = _extract_cta_descriptors(intent, cta_presets)
    cta_bg_hex = str(_read_attr(intent, "cta_bg_hex", "#1E40AF") or "#1E40AF").strip()
    inner_art, outer_ambient, contrast_note = _extract_wallpaper_parts(intent)
    camera_framing, subject_mode, palette_key, bg_stage_hint, lighting_sig = _extract_framing_and_stage(intent, style_spec)
    cta_material_id = str(_read_attr(intent, "cta_material_id", "") or "").strip()

    resolved_targets = dict(TARGET_SIZES)
    if target_sizes:
        resolved_targets.update({k: (int(v[0]), int(v[1])) for k, v in target_sizes.items()})
    resolved_renders = dict(resolved_targets)
    if render_sizes:
        resolved_renders.update({k: (int(v[0]), int(v[1])) for k, v in render_sizes.items()})

    specs: list[RenderedPromptSpec] = []
    for spec_key in spec_keys:
        target_size = resolved_targets[spec_key]
        render_size = resolved_renders.get(spec_key, target_size)
        is_narrow = spec_key in NARROW_SPEC_KEYS
        references_master = spec_key != MASTER_SPEC_KEY
        role = "master" if spec_key == MASTER_SPEC_KEY else ("derived_narrow" if is_narrow else "derived_wide")
        rw, rh = render_size
        tw, th = target_size
        border_lock = (
            "consistent brushed-metal bezel trim matching Reference 1"
            if cta_material_id == "brushed_metal" and references_master
            else (
                "consistent brushed-metal bezel trim"
                if cta_material_id == "brushed_metal"
                else "clean solid-edge border with NO thick silver frame"
            )
        )

        # Block 1: Visual Style & Stage Direction (fully style-driven, compact for NB3 gateway limit)
        style_parts = [f"Art direction: {_truncate_clause(style_media, 175)}."]
        if palette_hint:
            style_parts.append(f"Palette: {_truncate_clause(palette_hint, 75)}.")
        if texture_hint:
            style_parts.append(f"Finish: {_truncate_clause(texture_hint, 70)}.")
        if palette_key:
            style_parts.append(f"Mood: {palette_key}.")
        if is_wallpaper:
            style_parts.append(
                "Separate the glowing 4K screen from the bold styled outer stage via complementary contrast and rim glow."
            )
        block_style = " ".join(style_parts)

        # Block 2: Composition & Framing (honors Stage 3 background_stage, camera_framing, subject_mode)
        if is_wallpaper:
            screen_art = _polish_wallpaper_screen_art(inner_art, is_narrow=is_narrow, max_chars=150)
            stage_bg = _polish_wallpaper_stage_bg(bg_stage_hint or outer_ambient, max_chars=175)
            if is_narrow:
                height_pct = "68%–76%" if spec_key == "exact_265" else "58%–64%"
                block_comp = (
                    f"Composition ({tw}x{th} strip, raw {rw}x{rh}): "
                    f"horizontal landscape-oriented modern punch-hole smartphone (zero wide notch) on the left, long edge parallel to canvas, "
                    f"{height_pct} height, corners inside margins, never an upright tall portrait phone. "
                    f"Screen shows {screen_art} (no clock or UI chrome) against {stage_bg}. "
                    "Leave a clean right zone for the button."
                )
            else:
                framing_clause = f" ({camera_framing})" if camera_framing else ""
                block_comp = (
                    f"Composition ({tw}x{th} banner, raw {rw}x{rh}): "
                    "single seamless scene (no split-screen or duplicate hero). "
                    f"Portrait slim-bezel punch-hole smartphone (zero wide notch){framing_clause} angled on one side showing {screen_art} "
                    f"(no clock or UI chrome) against {stage_bg}, open opposite space for headline and CTA."
                )
        else:
            scene_clean = _truncate_clause(_strip_internal_enum_tags(visual_cue), 170)
            stage_clean = _truncate_clause(bg_stage_hint, 165)
            framing_bits = [x for x in (camera_framing and f"{camera_framing} framing", subject_mode) if x]
            framing_suffix = f" ({', '.join(framing_bits)})" if framing_bits else ""
            stage_clause = f" against {stage_clean}" if stage_clean and stage_clean.lower() not in scene_clean.lower() else ""
            if is_narrow:
                block_comp = (
                    f"Composition ({tw}x{th} strip, raw {rw}x{rh}): "
                    f"continuous scene showing {scene_clean}{framing_suffix}{stage_clause} on the left, clean right zone for the button."
                )
            else:
                block_comp = (
                    f"Composition ({tw}x{th} banner, raw {rw}x{rh}): "
                    f"single seamless scene featuring {scene_clean}{framing_suffix}{stage_clause} (no split-screen or duplicate hero), "
                    "open opposite space for headline and CTA."
                )

        # Block 3: Lighting, Lens & Materiality
        light_bits = [
            f"Lighting: {_truncate_clause(lighting_sig, 120)}." if lighting_sig else "Lighting: crisp commercial studio rim light and depth bokeh."
        ]
        if is_wallpaper and contrast_note:
            cn = _polish_contrast_note(contrast_note, max_chars=140)
            if cn and cn.lower() not in (lighting_sig or "").lower():
                light_bits.append(f"{cn[:1].upper()}{cn[1:]}.")
        if clean_color and clean_color.lower() not in " ".join(light_bits).lower():
            light_bits.append(f"Accents: {_truncate_clause(clean_color, 85)}.")
        if clean_hook and not _is_competing_cta_cue(clean_hook, cta_label):
            light_bits.append(f"Focus: {_truncate_clause(clean_hook, 60)}.")
        block_light = " ".join(light_bits)

        # Block 4: Typography & CTA Craft
        short_shape = _truncate_clause(shape_desc, 75)
        short_mat = _truncate_clause(material_desc, 75)
        if is_narrow:
            bounds = "34%–38%W × 61%–64%H" if spec_key == "exact_160" else "28%–34%W × 38%–44%H"
            block_type = (
                f"Button: right-side floating CTA ({bounds}, 3% right inset, vertically centered), "
                f"{short_shape}, {short_mat}, fill {cta_bg_hex}, {border_lock}, soft shadow. "
                f'ONLY exact single-line bold white label "{cta_label}" (preserve exact capitalization) inside; '
                "zero headline or extra text outside."
            )
        else:
            outside_rule = (
                "Place headline and CTA strictly OUTSIDE the smartphone screen on the open stage."
                if is_wallpaper
                else "Place headline and CTA in open space with generous margins."
            )
            hl_clause = (
                f'Exact headline "{headline}" in bold display type. '
                if headline
                else ""
            )
            block_type = (
                f"Typography: {outside_rule} {hl_clause}"
                f'One CTA button labeled "{cta_label}" (preserve exact capitalization; {short_shape}, {short_mat}, fill {cta_bg_hex}, {border_lock}, bold white text, soft shadow).'
            )

        # Block 5: Continuity & Cleanliness
        clean_parts = []
        if references_master:
            clean_parts.append(
                "Continuity: match Reference 1 wallpaper art, stage style, palette, punch-hole display, lighting, and button finish."
            )
        if geometry_mode == "safe_band_extract":
            sb = _GPT_SAFE_BAND_RULES.get(spec_key)
            if sb:
                clean_parts.append(
                    f"Safe-band ({sb['canvas_label']}): keep subject, corners, and CTA inside {sb['band']}; calm bleed in {sb['bleed']}."
                )
        clean_parts.append("Full-bleed finish: no watermarks, store badges, black bars, or letterbox.")
        block_clean = " ".join(clean_parts)

        prompt_text = _clean_whitespace(" ".join([block_style, block_comp, block_light, block_type, block_clean]))
        slot = PromptSlot(
            spec_key=spec_key,
            role=role,
            target_size=target_size,
            render_size=render_size,
            geometry_mode=geometry_mode,
        )
        specs.append(
            RenderedPromptSpec(
                spec_key=spec_key,
                slot=slot,
                prompt_text=prompt_text,
                negative_guidance=(
                    "no split-screen, no diptych, no duplicate hero, no store badges, no watermark, no black bars, no letterbox"
                    if not is_narrow
                    else "no text outside button, no headline, no upright portrait phone, no cropped letters, no black borders, no letterbox"
                ),
                char_count=len(prompt_text),
                references_master=references_master,
                metadata={
                    "prompt_profile": provider_id,
                    "recommended_max_chars": profile.recommended_max_chars,
                    "hard_max_chars": profile.hard_max_chars,
                    "inspiration_run_id": inspiration_run_id,
                    "snapshot_fingerprint": snapshot_fp,
                    "is_wallpaper": is_wallpaper,
                },
            )
        )

    prompt_set = RenderedPromptSet(
        intent_id=str(_read_attr(intent, "intent_id", "") or ""),
        provider_id=provider_id,
        specs=tuple(specs),
        intent_fingerprint=str(_read_attr(intent, "fingerprint", "") or ""),
    )
    report = validate_prompt_set_for_model(prompt_set, intent, provider_id=provider_id, category=category)
    return _attach_validation_metadata(prompt_set, report, provider_id), report


def render_seedream_prompt_set(
    intent: Any,
    snapshot: Any,
    *,
    category: CategorySpec | Any = None,
    target_sizes: Mapping[str, tuple[int, int]] | None = None,
    render_sizes: Mapping[str, tuple[int, int]] | None = None,
    style_spec: StyleSpec | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    provider_id: str = "seedream55",
    spec_keys: Sequence[str] = STANDARD_SPEC_KEYS,
) -> tuple[RenderedPromptSet, PromptL1Report]:
    """Seedream 5.5 专属高密度零冗余渲染器（1050/1425 严格预算 + 规范校验）。"""
    profile = get_model_prompt_profile(provider_id)
    prompt_set, compile_report = compile_prompt_set(
        intent,
        snapshot,
        category=category,
        target_sizes=target_sizes,
        render_sizes=render_sizes,
        geometry_mode="exact_ratio",
        style_spec=style_spec,
        cta_presets=cta_presets,
        provider_id=provider_id,
        spec_keys=spec_keys,
        recommended_max_chars_override=profile.recommended_max_chars,
        hard_max_chars_override=profile.hard_max_chars,
    )
    norm_report = validate_prompt_set_for_model(prompt_set, intent, provider_id=provider_id, category=category)
    merged_report = PromptL1Report(
        intent_id=prompt_set.intent_id,
        provider_id=provider_id,
        passed=compile_report.passed and norm_report.passed,
        blocking_issues=(*compile_report.blocking_issues, *norm_report.blocking_issues),
        warnings=(*compile_report.warnings, *norm_report.warnings),
        repairs=compile_report.repairs,
        rounds_used=compile_report.rounds_used,
    )
    return _attach_validation_metadata(prompt_set, merged_report, provider_id), merged_report


def render_gpt_image_prompt_set(
    intent: Any,
    snapshot: Any,
    *,
    category: CategorySpec | Any = None,
    target_sizes: Mapping[str, tuple[int, int]] | None = None,
    render_sizes: Mapping[str, tuple[int, int]] | None = None,
    style_spec: StyleSpec | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    provider_id: str = "gpt_image_26",
    spec_keys: Sequence[str] = STANDARD_SPEC_KEYS,
) -> tuple[RenderedPromptSet, PromptL1Report]:
    """GPT Image 2.6 Safe-Band 精确垂直安全带分层渲染器（1650/2000 预算，永不截断 Ref 1）。"""
    inspiration_run_id, snapshot_fp = verify_upstream_binding(intent, snapshot)
    profile = get_model_prompt_profile(provider_id)
    category_id = _get_category_id(intent, category)
    is_wallpaper = _is_wallpaper_intent(intent, category, category_id)
    style_media = _extract_style_media(intent, style_spec)
    visual_cue, color_cue, hook_cue = _extract_visual_color_hook(intent)
    clean_color = _strip_internal_enum_tags(color_cue)
    clean_hook = _strip_internal_enum_tags(hook_cue)
    headline, cta_label = _extract_copy(intent)
    shape_desc, material_desc = _extract_cta_descriptors(intent, cta_presets)
    cta_bg_hex = str(_read_attr(intent, "cta_bg_hex", "#1E40AF") or "#1E40AF").strip()
    inner_art, outer_ambient, contrast_note = _extract_wallpaper_parts(intent)
    camera_framing, subject_mode, palette_key, bg_stage_hint, lighting_sig = _extract_framing_and_stage(intent, style_spec)

    resolved_targets = dict(TARGET_SIZES)
    if target_sizes:
        resolved_targets.update({k: (int(v[0]), int(v[1])) for k, v in target_sizes.items()})
    resolved_renders = dict(resolved_targets)
    if render_sizes:
        resolved_renders.update({k: (int(v[0]), int(v[1])) for k, v in render_sizes.items()})

    specs: list[RenderedPromptSpec] = []
    for spec_key in spec_keys:
        target_size = resolved_targets[spec_key]
        render_size = resolved_renders.get(spec_key, target_size)
        is_narrow = spec_key in NARROW_SPEC_KEYS
        references_master = spec_key != MASTER_SPEC_KEY
        role = "master" if spec_key == MASTER_SPEC_KEY else ("derived_narrow" if is_narrow else "derived_wide")
        sb = _GPT_SAFE_BAND_RULES[spec_key]
        rw, rh = render_size

        parts: list[str] = [
            f"Safe-band {sb['canvas_label']}: place every essential subject, device edge, headline, and button strictly inside central band {sb['band']}; keep {sb['bleed']} as seamless extendable styled background with zero text or critical edges.",
            f"Style: {style_media}.",
        ]
        if is_wallpaper:
            screen_art = _clean_screen_art_for_orientation(inner_art, is_narrow=is_narrow)
            stage_bg = _clean_whitespace(bg_stage_hint or outer_ambient).strip(" ,.;") or "complementary style-driven commercial graphic stage"
            if is_narrow:
                height_pct = "68%–76%" if spec_key == "exact_265" else "58%–64%"
                parts.append(
                    f"Subject: horizontal landscape-oriented modern punch-hole smartphone (zero wide notch) on the left side inside {sb['band']}, long edge parallel to canvas, {height_pct} of band height, all four corners safely inside margins, never an upright tall portrait phone. "
                    f"Clean screen shows {screen_art} (no lock-screen clock, battery, or status UI) set against {stage_bg}."
                )
            else:
                framing_clause = f" ({camera_framing} angle)" if camera_framing else ""
                parts.append(
                    f"Subject: single continuous seamless scene with a flagship portrait slim-bezel punch-hole smartphone (zero wide notch){framing_clause} angled subtly on one side inside {sb['band']}; "
                    f"screen shows {screen_art} (no lock-screen clock, battery, or status UI) set against {stage_bg}. "
                    "No split-screen, no diptych, no duplicate hero."
                )
        else:
            scene_clean = _clean_whitespace(_strip_internal_enum_tags(visual_cue)).strip(" ,.;")
            stage_clean = _clean_whitespace(bg_stage_hint).strip(" ,.;")
            framing_bits = [x for x in (camera_framing and f"{camera_framing} framing", subject_mode) if x]
            framing_suffix = f" ({', '.join(framing_bits)})" if framing_bits else ""
            stage_clause = f" against {stage_clean}" if stage_clean and stage_clean.lower() not in scene_clean.lower() else ""
            if is_narrow:
                parts.append(
                    f"Subject: single continuous left-to-right scene showing {scene_clean}{framing_suffix}{stage_clause} inside {sb['band']} on the left, leaving the right side open and unobstructed."
                )
            else:
                parts.append(
                    f"Subject: single continuous seamless scene featuring {scene_clean}{framing_suffix}{stage_clause} inside {sb['band']} with no split-screen, no diptych, and no duplicate hero."
                )

        if palette_key:
            parts.append(f"Color mood: {palette_key}.")
        if clean_color and not (is_wallpaper and contrast_note and clean_color.lower() in contrast_note.lower()):
            parts.append(f"Color palette: {clean_color}.")
        if is_wallpaper and (contrast_note or lighting_sig):
            cn = _clean_whitespace(contrast_note or lighting_sig).rstrip(".")
            parts.append(f"Lighting separation: {cn}, with crisp rim glow around the glass display.")
        elif lighting_sig:
            parts.append(f"Lighting: {lighting_sig}.")
        if clean_hook and not _is_competing_cta_cue(clean_hook, cta_label):
            parts.append(f"Creative focus: {clean_hook}.")

        if is_narrow:
            bounds = "34%–38%W × 61%–64%H" if spec_key == "exact_160" else "28%–34%W × 38%–44%H"
            parts.append(
                f"Button: anchor one floating UI button on the right inside {sb['band']} ({bounds} of the cropped band, 3% right inset, vertically centered), "
                f"styled as {shape_desc}, {material_desc}, solid fill {cta_bg_hex}, soft shadow, bold single-line white text."
            )
            parts.append(
                f'Render ONLY the exact CTA label "{cta_label}" (preserve exact capitalization) once inside the button. '
                "Zero headline, zero subtitle, and zero standalone text outside the button; full-bleed edge-to-edge frame with zero black borders or letterbox."
            )
        else:
            if is_wallpaper:
                parts.append(
                    "Place both the headline and CTA button strictly outside the smartphone screen in the open graphic stage space beside the device, never overlapping the display."
                )
            if headline:
                parts.append(
                    f'Set exact headline "{headline}" in crisp modern bold display typography and one CTA button labeled "{cta_label}" '
                    f"({shape_desc}, {material_desc}, fill {cta_bg_hex}, bold white text)."
                )
            else:
                parts.append(
                    f'Render one CTA button labeled "{cta_label}" ({shape_desc}, {material_desc}, fill {cta_bg_hex}, bold white text).'
                )

        if references_master:
            parts.append(
                f"Reference 1 master consistency: keep exact hero identity, wallpaper motif, palette, lighting direction, and CTA finish aligned with Ref 1 master image while adapting cleanly to {rw}x{rh}."
            )

        prompt_text = _clean_whitespace(" ".join(parts))
        slot = PromptSlot(
            spec_key=spec_key,
            role=role,
            target_size=target_size,
            render_size=render_size,
            geometry_mode="safe_band_extract",
        )
        specs.append(
            RenderedPromptSpec(
                spec_key=spec_key,
                slot=slot,
                prompt_text=prompt_text,
                negative_guidance=(
                    "no split-screen, no diptych, no duplicate hero, no black bars, no letterbox"
                    if not is_narrow
                    else "no text outside button, no headline, no upright portrait phone, no cropped corners, no black borders, no letterbox"
                ),
                char_count=len(prompt_text),
                references_master=references_master,
                metadata={
                    "prompt_profile": provider_id,
                    "safe_band": sb["band"],
                    "recommended_max_chars": profile.recommended_max_chars,
                    "hard_max_chars": profile.hard_max_chars,
                    "inspiration_run_id": inspiration_run_id,
                    "snapshot_fingerprint": snapshot_fp,
                    "is_wallpaper": is_wallpaper,
                },
            )
        )

    prompt_set = RenderedPromptSet(
        intent_id=str(_read_attr(intent, "intent_id", "") or ""),
        provider_id=provider_id,
        specs=tuple(specs),
        intent_fingerprint=str(_read_attr(intent, "fingerprint", "") or ""),
    )
    report = validate_prompt_set_for_model(prompt_set, intent, provider_id=provider_id, category=category)
    return _attach_validation_metadata(prompt_set, report, provider_id), report


_DIVERSITY_ACCENTS: tuple[str, ...] = (
    "diagonal dynamic perspective with bold foreground depth",
    "elevated editorial studio angle with crisp rim separation",
    "asymmetric wide negative-space rhythm with luminous prism highlights",
    "dramatic low-angle hero energy with layered graphic depth",
    "playful balanced three-quarter angle with vibrant bokeh sparks",
    "refined sweeping arc composition with rich tonal contrast",
)


def _prompt_tokens(text: str) -> set[str]:
    stop = {"the", "and", "with", "for", "from", "into", "that", "this", "zero", "only", "one", "clean", "exact", "single", "bold", "crisp"}
    return {t for t in re.findall(r"[a-z0-9]{4,}", text.lower()) if t not in stop}


def lint_and_repair_prompt_batch(
    prompt_sets: Sequence[RenderedPromptSet],
    intents: Sequence[Any],
    *,
    max_jaccard: float = 0.55,
) -> tuple[list[RenderedPromptSet], list[AutoRepairRecord]]:
    """跨套 Prompt 语义重合门禁：检测同批 10–20 套 exact_625 相似度并确定性注入差异化构图/光影修饰。"""
    updated = list(prompt_sets)
    repairs: list[AutoRepairRecord] = []
    seen_tokens: list[set[str]] = []

    for idx, ps in enumerate(updated):
        master_idx = next((i for i, sp in enumerate(ps.specs) if sp.spec_key == MASTER_SPEC_KEY), None)
        if master_idx is None:
            seen_tokens.append(set())
            continue
        master = ps.specs[master_idx]
        cur_toks = _prompt_tokens(master.prompt_text)
        max_sim = max(
            (len(cur_toks & prev) / len(cur_toks | prev) for prev in seen_tokens if prev and cur_toks),
            default=0.0,
        )
        if max_sim > max_jaccard:
            profile = get_model_prompt_profile(ps.provider_id)
            accent = _DIVERSITY_ACCENTS[idx % len(_DIVERSITY_ACCENTS)]
            suffix = f" Visual variation: {accent}."
            if len(master.prompt_text) + len(suffix) <= profile.hard_max_chars:
                new_text = f"{master.prompt_text}{suffix}"
                new_master = master.model_copy(update={"prompt_text": new_text, "char_count": len(new_text)})
                new_specs = list(ps.specs)
                new_specs[master_idx] = new_master
                updated[idx] = ps.model_copy(update={"specs": tuple(new_specs)})
                cur_toks = _prompt_tokens(new_text)
                intent_id = str(_read_attr(intents[idx], "intent_id", ps.intent_id)) if idx < len(intents) else ps.intent_id
                repairs.append(
                    AutoRepairRecord(
                        round_index=1,
                        spec_key=f"{intent_id}.exact_625",
                        rule_id="batch_prompt_jaccard_high",
                        before_excerpt=f"max_jaccard={max_sim:.2f}",
                        after_excerpt=accent,
                        reason=f"跨套 Prompt 语义重合过高 (>{max_jaccard:.2f})，已自动注入差异化视觉变体",
                    )
                )
        seen_tokens.append(cur_toks)
    return updated, repairs
