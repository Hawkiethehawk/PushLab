"""分级 ``LOCKED`` / ``TRIM`` 提示词槽位编译器与 ``PromptAutoRepair``（Layer 3）。

核心原则（D4 / D8 / D9）：
- 零跨引擎正则剥离（无 ``re.sub`` 清洗他方提示词）；
- 所有 ``LOCKED`` 槽位严禁丢弃或截断；仅 ``TRIM`` 槽位在超出 ``hard_max_chars`` 时裁剪；
- 双档字符预算严格从 ``cta_presets.prompt_budget`` 读取（不在源码硬编码）；
- D8：``PromptAutoRepair`` 最多执行 3 轮确定性修复并记录 ``AutoRepairRecord``；
- D9：保留 ``intent.copy_906`` 中合理合法的 Unicode Emoji，绝不剥离真实 Emoji。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import re
from typing import Any

from pushlab2.core.contracts import (
    AutoRepairRecord,
    CategorySpec,
    CreativeIntent,
    CtaPresetsConfig,
    GeometryMode,
    PromptL1Report,
    PromptSlot,
    ReferencePoolSnapshot,
    RenderedPromptSet,
    RenderedPromptSpec,
    StyleSpec,
)
from pushlab2.providers.base import (
    MASTER_SPEC_KEY,
    NARROW_SPEC_KEYS,
    STANDARD_SPEC_KEYS,
    TARGET_SIZES,
    WIDE_SPEC_KEYS,
    verify_upstream_binding,
)

MAX_REPAIR_ROUNDS = 3

# 非零售/烘焙品类中需要自动修正的跨品类污染词
_RETAIL_BAKERY_CATEGORIES: frozenset[str] = frozenset(
    {
        "cake_merge",
        "bakery",
        "retail",
        "supermarket",
        "grocery",
        "shop_sort",
        "merge_cake",
        "dessert_merge",
    }
)
_SHELF_LEAK_RE = re.compile(r"\b(shelves|shelf|bakery shelves|display shelves|grocery aisle)\b", re.IGNORECASE)
_WALLPAPER_MATCH_RE = re.compile(
    r"\bmatch\s+(?:the\s+)?(?:world|theme|palette|mood|colors?|atmosphere)(?:\s+inside(?:\s+and\s+outside|\s*/\s*outside)?)?\b",
    re.IGNORECASE,
)

_DEFAULT_STYLE_MEDIA = (
    "Polished contemporary commercial illustration, crisp clean contours, refined lighting, balanced depth"
)
_DEFAULT_SHAPE_DESC = "smooth fully rounded capsule pill button with clean symmetrical end-caps"
_DEFAULT_MATERIAL_DESC = "smooth satin-matte lacquered finish with gentle diffused edge shading"

_WIDE_CONTINUOUS_GUARD = (
    "Single continuous seamless scene with one focal hero and one main surface; "
    "no split-screen, no diptych, no vertical seam, no duplicate hero."
)
_WIDE_WALLPAPER_UI_OUTSIDE_GUARD = (
    "Place the headline and CTA button strictly outside the smartphone screen on the open stage space, "
    "never overlapping the wallpaper artwork inside the display; preserve exact capitalization."
)
_NARROW_TEXT_EXCLUSIVITY = (
    "Render the CTA label once inside the single right button only; "
    "zero headline, zero subtitle, and zero standalone text anywhere outside the button; "
    "keep the upper edge clean with zero cropped letters."
)
_NARROW_ASPECT_GUARD = (
    "Full-bleed edge-to-edge frame with no letterbox, no black borders, and no pillarbox."
)
_WALLPAPER_DUAL_WORLD_DESC = (
    "Wallpaper dual-world contrast: high-contrast 4K glowing artwork displayed inside a flagship portrait smartphone "
    "against a muted ambient backdrop outside."
)
_DANGLING_TAIL_RE = re.compile(
    r"(?:[\s,;:\-]+(?:the|a|an|of|to|in|on|with|and|or|for|by|over|vs|from|into|at|as|is|are|quiet|softly|calm))+\s*$",
    re.IGNORECASE,
)


def _trim_without_dangling(text: str, max_len: int) -> str:
    """按词边界截断并剥离末尾悬垂介词/冠词/连词，防止出现 ``...the.`` 或 ``...over.`` 残句。"""
    cleaned = _clean_whitespace(text).rstrip(".;, ")
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[:max_len].rsplit(" ", 1)[0].rstrip(" ,.;:-")
    for _ in range(4):
        stripped = _DANGLING_TAIL_RE.sub("", cut).rstrip(" ,.;:-")
        if stripped == cut or len(stripped) < 8:
            break
        cut = stripped
    return cut


@dataclass
class _CompiledSlot:
    slot_id: str
    text: str
    locked: bool
    removable_order: int = 0  # 仅对 TRIM 槽位生效，越大越先裁剪


@dataclass
class _SlotDraft:
    spec_key: str
    role: str
    target_size: tuple[int, int]
    render_size: tuple[int, int]
    geometry_mode: GeometryMode
    locked_slots: dict[str, str] = field(default_factory=dict)
    trim_slots: list[_CompiledSlot] = field(default_factory=list)
    required_locked_keys: tuple[str, ...] = ()
    is_wallpaper: bool = False
    is_retail_or_bakery: bool = False
    canonical_locked_defaults: dict[str, str] = field(default_factory=dict)


def _clean_whitespace(text: str) -> str:
    collapsed = re.sub(r"[ \t]+", " ", text)
    collapsed = re.sub(r"\s*([.;,])\s*", r"\1 ", collapsed)
    collapsed = re.sub(r"([.;,]){2,}", lambda m: m.group(0)[0], collapsed)
    return collapsed.strip()


def _normalize_excerpt(text: str, limit: int = 80) -> str:
    cleaned = _clean_whitespace(text)
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


def _read_attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    value = getattr(obj, name, None)
    if value is not None:
        return value
    extra = getattr(obj, "__pydantic_extra__", None)
    if isinstance(extra, dict) and name in extra:
        return extra[name]
    return default


def _get_category_id(intent: Any, category: Any) -> str:
    cid = _read_attr(intent, "category_id") or _read_attr(category, "category_id") or ""
    return str(cid).strip().lower()


def _is_retail_or_bakery_category(category_id: str) -> bool:
    if category_id in _RETAIL_BAKERY_CATEGORIES:
        return True
    return any(tok in category_id for tok in ("cake", "bakery", "dessert", "shelf", "retail", "supermarket"))


def _is_wallpaper_intent(intent: Any, category: Any, category_id: str) -> bool:
    if _read_attr(intent, "wallpaper_dual_world"):
        return True
    if _read_attr(category, "dual_world_mode") == "high_contrast_screen_vs_ambient":
        return True
    return "wallpaper" in category_id


def _extract_style_media(intent: Any, style_spec: StyleSpec | None) -> str:
    if style_spec is not None and style_spec.media_prefix.strip():
        return style_spec.media_prefix.strip()
    custom = _read_attr(intent, "style_media")
    if isinstance(custom, str) and custom.strip():
        return custom.strip()
    return _DEFAULT_STYLE_MEDIA


def _extract_cta_descriptors(intent: Any, cta_presets: CtaPresetsConfig | None) -> tuple[str, str]:
    shape_id = str(_read_attr(intent, "cta_shape_id", "") or "").strip()
    material_id = str(_read_attr(intent, "cta_material_id", "") or "").strip()
    shape_desc = _DEFAULT_SHAPE_DESC
    material_desc = _DEFAULT_MATERIAL_DESC
    if cta_presets is not None:
        for shape in cta_presets.shapes:
            if shape.shape_id == shape_id:
                shape_desc = shape.prompt_descriptor.strip()
                break
        for mat in cta_presets.materials:
            if mat.material_id == material_id:
                material_desc = mat.prompt_descriptor.strip()
                break
    return shape_desc, material_desc


def _extract_visual_color_hook(intent: Any) -> tuple[str, str, str]:
    dual = _read_attr(intent, "dual_world")
    pillar = _read_attr(intent, "pillar_trace")

    visual = _read_attr(intent, "visual_cue")
    if not (isinstance(visual, str) and visual.strip()):
        parts: list[str] = []
        hero = _read_attr(dual, "hero_subject")
        setting = _read_attr(dual, "setting_description")
        if hero:
            parts.append(str(hero).strip())
        if setting:
            parts.append(str(setting).strip())
        visual = " in ".join(parts) if parts else "clear focal hero subject in clean setting"

    color = _read_attr(intent, "color_cue")
    if not (isinstance(color, str) and color.strip()):
        palette = _read_attr(dual, "color_palette") or ()
        if isinstance(palette, (list, tuple)) and palette:
            color = ", ".join(str(c).strip() for c in palette if str(c).strip())
        else:
            color = str(_read_attr(intent, "cta_bg_hex", "#1E40AF")).strip()

    hook = _read_attr(intent, "hook_cue")
    if not (isinstance(hook, str) and hook.strip()):
        angle = _read_attr(pillar, "angle") or _read_attr(pillar, "label") or "clear instant value"
        hook = str(angle).strip()

    return str(visual).strip(), str(color).strip(), str(hook).strip()


def _extract_copy(intent: Any) -> tuple[str, str]:
    copy_906 = _read_attr(intent, "copy_906")
    headline = str(_read_attr(copy_906, "headline", "") or "").strip()
    cta_label = str(_read_attr(copy_906, "cta_label", "") or "").strip() or "Open"
    return headline, cta_label


def _compact_clause(text: str, max_len: int) -> str:
    return _trim_without_dangling(text, max_len)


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


def _strip_internal_enum_tags(text: str) -> str:
    cleaned = re.sub(r"\s*\((?:live_4pillar|evergreen_baseline)\)\s*", " ", str(text or ""), flags=re.IGNORECASE)
    return _clean_whitespace(cleaned).strip(" .;,-")


def _is_competing_cta_cue(text: str, cta_label: str = "") -> bool:
    norm = _clean_whitespace(str(text or "")).strip(" .;,-").lower()
    if not norm:
        return True
    if norm in _COMPETING_CTA_CUES:
        return True
    if cta_label and norm == cta_label.strip().lower():
        return True
    return False


def _build_wallpaper_slot(intent: Any, spec_key: str = "exact_625") -> tuple[str, str]:
    """返回 ``(locked_dual_world_text, optional_trim_contrast_directive)``。

    严格区分宽/窄画幅手机方向：
    - 宽图（``exact_625`` / ``exact_500``）：竖屏超窄边框旗舰手机；
    - 窄图（``exact_265`` / ``exact_160``）：强制横屏智能手机（``horizontal landscape-oriented smartphone``），
      长边与画布平行、四角完整入框，严禁竖屏手机。
    """
    is_narrow = spec_key in NARROW_SPEC_KEYS
    if is_narrow:
        height_pct = "68%–76%" if spec_key == "exact_265" else "58%–64%"
        device_clause = (
            f"horizontal landscape-oriented modern punch-hole smartphone (zero wide notch), long edge parallel to canvas, "
            f"{height_pct} height, all four corners inside margins, never an upright tall portrait phone"
        )
    else:
        device_clause = "flagship portrait slim-bezel punch-hole smartphone (zero wide notch)"

    custom = _read_attr(intent, "wallpaper_dual_world")
    if isinstance(custom, str) and custom.strip():
        inner_clean = _compact_clause(custom.strip(), 80 if is_narrow else 120)
        if "high-contrast" not in inner_clean.lower():
            inner_clean = f"high-contrast {inner_clean}"
        return f"Dual-world display: {inner_clean} in {device_clause} against a complementary style-driven stage.", ""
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
        directive = str(custom.get("contrast_directive") or "").strip()
        if inner or outer or directive:
            inner_src = re.sub(
                r"\b(?:portrait|upright)\s+(?:slim-bezel\s+)?smartphone(?:\s+screen)?\b",
                "",
                inner,
                flags=re.IGNORECASE,
            )
            inner_src = re.sub(r"\bdisplayed inside a sleek flagship\b", "", inner_src, flags=re.IGNORECASE)
            inner_src = _clean_whitespace(inner_src).strip(" ,.;")
            inner_max = 80 if is_narrow else 120
            outer_max = 75 if is_narrow else 110
            inner_clean = _compact_clause(inner_src, inner_max) if inner_src else "4K glowing artwork"
            if "high-contrast" not in inner_clean.lower():
                inner_clean = f"high-contrast {inner_clean}"
            outer_clean = _compact_clause(outer, outer_max) if outer else "complementary style-driven stage backdrop"
            locked_text = (
                f"Dual-world display: {device_clause} showing {inner_clean} (no clock or status UI) "
                f"against {outer_clean}."
            )
            return locked_text, directive
    return (
        f"Dual-world display: {device_clause} showing high-contrast 4K glowing artwork (no clock or status UI) "
        "against a complementary style-driven stage backdrop.",
        "",
    )


def _build_narrow_cta_placement(
    spec_key: str,
    shape_desc: str,
    material_desc: str,
    cta_bg_hex: str,
) -> str:
    if spec_key == "exact_160":
        bounds = "34%–38%W × 61%–64%H"
    else:
        bounds = "28%–34%W × 38%–44%H"
    return (
        f"Right-side floating UI button over soft-focus background with gentle drop shadow "
        f"({bounds}, 3% right inset, 10% vertical safe margins, vertically centered), "
        f"single-line bold white text, {shape_desc}, {material_desc}, fill {cta_bg_hex}."
    )


def _aspect_hint_for_render(spec_key: str, render_size: tuple[int, int], geometry_mode: GeometryMode) -> str:
    if geometry_mode != "safe_band_extract":
        return ""
    rw, rh = render_size
    if rh <= 0:
        return ""
    ratio = rw / rh
    if spec_key in NARROW_SPEC_KEYS:
        if ratio >= 2.8:
            return "Safe-band 3:1 canvas: keep all primary action and button inside the central horizontal band."
        return "Safe-band 21:9 canvas: keep hero subject and right CTA centered inside the middle horizontal strip."
    return "Safe-band 3:2 canvas: keep primary subject, title, and CTA balanced inside the central horizontal band."


def _assemble_prompt_text(draft: _SlotDraft) -> str:
    segments: list[str] = []
    # 严格按稳定顺序输出所有 LOCKED 槽位
    for key in draft.required_locked_keys:
        value = draft.locked_slots.get(key, "").strip()
        if value:
            segments.append(value if value.endswith((".", "!", "?")) else f"{value}.")
    # 仅追加未被裁空的 TRIM 槽位
    for trim_slot in draft.trim_slots:
        value = trim_slot.text.strip()
        if value:
            segments.append(value if value.endswith((".", "!", "?")) else f"{value}.")
    return _clean_whitespace(" ".join(segments))


def _resolve_budget(cta_presets: CtaPresetsConfig | None) -> tuple[int, int]:
    if cta_presets is not None:
        return (
            int(cta_presets.prompt_budget.recommended_max_chars),
            int(cta_presets.prompt_budget.hard_max_chars),
        )
    # 仅在未传入 cta_presets 时使用保守兜底（非硬编码推荐档常量）
    return (900, 1425)


class PromptAutoRepair:
    """确定性提示词自动修复器（D8：最多 3 轮，零成本，不触碰 ``LOCKED`` 核心语义）。"""

    def __init__(self, *, max_rounds: int = MAX_REPAIR_ROUNDS) -> None:
        self.max_rounds = max(1, min(MAX_REPAIR_ROUNDS, max_rounds))

    def repair_draft(
        self,
        draft: _SlotDraft,
        *,
        hard_max_chars: int,
    ) -> tuple[str, list[AutoRepairRecord], int, list[str]]:
        repairs: list[AutoRepairRecord] = []
        blocking_issues: list[str] = []
        rounds_used = 0

        for round_index in range(1, self.max_rounds + 1):
            changed = False

            # 1) 补齐任何缺失的 LOCKED 槽位
            for key in draft.required_locked_keys:
                val = draft.locked_slots.get(key, "").strip()
                if not val:
                    restored = draft.canonical_locked_defaults.get(key, "").strip()
                    if restored:
                        draft.locked_slots[key] = restored
                        repairs.append(
                            AutoRepairRecord(
                                round_index=round_index,
                                spec_key=draft.spec_key,
                                rule_id="missing_locked_slot",
                                before_excerpt=f"{key}:<empty>",
                                after_excerpt=f"{key}:{_normalize_excerpt(restored)}",
                                reason=f"补齐缺失的 LOCKED 槽位 {key}",
                            )
                        )
                        changed = True

            # 2) 修复非零售/非烘焙品类的跨品类词泄漏（如 shelves）
            if not draft.is_retail_or_bakery:
                for key in list(draft.locked_slots.keys()):
                    val = draft.locked_slots[key]
                    if _SHELF_LEAK_RE.search(val):
                        fixed = _clean_whitespace(_SHELF_LEAK_RE.sub("clean background", val))
                        draft.locked_slots[key] = fixed
                        repairs.append(
                            AutoRepairRecord(
                                round_index=round_index,
                                spec_key=draft.spec_key,
                                rule_id="cross_category_leak",
                                before_excerpt=_normalize_excerpt(val),
                                after_excerpt=_normalize_excerpt(fixed),
                                reason="移除非烘焙/零售品类中的跨品类词 shelves",
                            )
                        )
                        changed = True
                for trim_slot in draft.trim_slots:
                    if _SHELF_LEAK_RE.search(trim_slot.text):
                        before = trim_slot.text
                        trim_slot.text = _clean_whitespace(_SHELF_LEAK_RE.sub("clean background", before))
                        repairs.append(
                            AutoRepairRecord(
                                round_index=round_index,
                                spec_key=draft.spec_key,
                                rule_id="cross_category_leak",
                                before_excerpt=_normalize_excerpt(before),
                                after_excerpt=_normalize_excerpt(trim_slot.text),
                                reason="移除非烘焙/零售品类 TRIM 槽位中的 shelves",
                            )
                        )
                        changed = True

            # 3) 修复壁纸模式中矛盾的 "match world/theme/palette inside/outside" 表述
            if draft.is_wallpaper:
                for key in list(draft.locked_slots.keys()):
                    val = draft.locked_slots[key]
                    if _WALLPAPER_MATCH_RE.search(val):
                        fixed = _clean_whitespace(
                            _WALLPAPER_MATCH_RE.sub(
                                "contrast high-glow artwork inside screen against muted ambient backdrop outside",
                                val,
                            )
                        )
                        draft.locked_slots[key] = fixed
                        repairs.append(
                            AutoRepairRecord(
                                round_index=round_index,
                                spec_key=draft.spec_key,
                                rule_id="wallpaper_match_phrase",
                                before_excerpt=_normalize_excerpt(val),
                                after_excerpt=_normalize_excerpt(fixed),
                                reason="将壁纸矛盾短语替换为高对比双世界表述",
                            )
                        )
                        changed = True
                for trim_slot in draft.trim_slots:
                    if _WALLPAPER_MATCH_RE.search(trim_slot.text):
                        before = trim_slot.text
                        trim_slot.text = ""
                        repairs.append(
                            AutoRepairRecord(
                                round_index=round_index,
                                spec_key=draft.spec_key,
                                rule_id="wallpaper_match_phrase",
                                before_excerpt=_normalize_excerpt(before),
                                after_excerpt="<removed>",
                                reason="移除壁纸 TRIM 槽位中的矛盾 match 短语",
                            )
                        )
                        changed = True

            # 4) 超硬上限时仅裁剪 TRIM 槽位，绝不截断任何 LOCKED 槽位
            rendered = _assemble_prompt_text(draft)
            if len(rendered) > hard_max_chars:
                removable = sorted(
                    (s for s in draft.trim_slots if s.text.strip()),
                    key=lambda item: item.removable_order,
                    reverse=True,
                )
                if removable:
                    for victim in removable:
                        before = victim.text
                        excess = len(_assemble_prompt_text(draft)) - hard_max_chars
                        if excess <= 0:
                            break
                        if len(before) <= excess + 8:
                            victim.text = ""
                            after = "<trimmed>"
                        else:
                            # 优先整块丢弃低优先 TRIM 槽位；若仍需缩短则按词边界去悬垂收尾
                            keep_len = max(0, len(before) - excess - 4)
                            cut = _trim_without_dangling(before, keep_len)
                            victim.text = cut if len(cut) >= 18 else ""
                            after = victim.text if victim.text else "<trimmed>"
                        repairs.append(
                            AutoRepairRecord(
                                round_index=round_index,
                                spec_key=draft.spec_key,
                                rule_id="length_over_hard_max",
                                before_excerpt=_normalize_excerpt(before),
                                after_excerpt=_normalize_excerpt(after),
                                reason=f"超出硬上限 {hard_max_chars} 字符，仅裁剪 TRIM 槽位 {victim.slot_id}",
                            )
                        )
                        changed = True
                        if len(_assemble_prompt_text(draft)) <= hard_max_chars:
                            break

            if changed:
                rounds_used = round_index
            else:
                break

        final_text = _assemble_prompt_text(draft)
        # 最终阻断校验（仅针对不可通过 TRIM 修复的硬伤）
        for key in draft.required_locked_keys:
            if not draft.locked_slots.get(key, "").strip():
                blocking_issues.append(f"{draft.spec_key}: 缺少 LOCKED 槽位 {key}")
        if not draft.is_retail_or_bakery and _SHELF_LEAK_RE.search(final_text):
            blocking_issues.append(f"{draft.spec_key}: 仍存在跨品类词 shelves")
        if draft.is_wallpaper and _WALLPAPER_MATCH_RE.search(final_text):
            blocking_issues.append(f"{draft.spec_key}: 壁纸仍存在矛盾 match inside/outside 短语")
        if len(final_text) > hard_max_chars:
            blocking_issues.append(
                f"{draft.spec_key}: 裁剪全部 TRIM 槽位后仍超硬上限 ({len(final_text)} > {hard_max_chars})"
            )

        return final_text, repairs, rounds_used, blocking_issues


def _build_draft_for_spec(
    *,
    intent: Any,
    category: Any,
    spec_key: str,
    target_size: tuple[int, int],
    render_size: tuple[int, int],
    geometry_mode: GeometryMode,
    style_spec: StyleSpec | None,
    cta_presets: CtaPresetsConfig | None,
    references_master: bool,
) -> _SlotDraft:
    category_id = _get_category_id(intent, category)
    is_wallpaper = _is_wallpaper_intent(intent, category, category_id)
    is_retail_or_bakery = _is_retail_or_bakery_category(category_id)
    is_narrow = spec_key in NARROW_SPEC_KEYS
    role = "master" if spec_key == MASTER_SPEC_KEY else ("derived_narrow" if is_narrow else "derived_wide")

    style_media = _extract_style_media(intent, style_spec)
    visual_cue, color_cue, hook_cue = _extract_visual_color_hook(intent)
    headline, cta_label = _extract_copy(intent)
    shape_desc, material_desc = _extract_cta_descriptors(intent, cta_presets)
    cta_bg_hex = str(_read_attr(intent, "cta_bg_hex", "#1E40AF") or "#1E40AF").strip()
    dual = _read_attr(intent, "dual_world")
    lighting_mood = str(_read_attr(dual, "lighting_mood", "") or "").strip()
    props = _read_attr(dual, "supporting_props") or ()
    camera_framing = str(_read_attr(dual, "camera_framing", "") or "").strip().replace("_", " ")
    subject_mode = str(_read_attr(dual, "subject_mode", "") or "").strip().replace("_", " ")
    bg_stage = str(_read_attr(dual, "background_stage", "") or "").strip()

    locked: dict[str, str] = {}
    canonical_defaults: dict[str, str] = {}
    required_keys: list[str] = []

    def _lock(slot_id: str, content: str) -> None:
        locked[slot_id] = content
        canonical_defaults[slot_id] = content
        required_keys.append(slot_id)

    _lock("style_media", f"Style: {style_media}")
    clean_color = _strip_internal_enum_tags(color_cue)
    clean_hook = _strip_internal_enum_tags(hook_cue)
    if is_wallpaper:
        dw_locked, wallpaper_contrast_trim = _build_wallpaper_slot(intent, spec_key)
        _lock("wallpaper_dual_world", dw_locked)
        # 若壁纸 dual_world 已完整表达场景，则不再重复塞入同样的 visual_cue；仅在非映射/显式补充场景时保留精简短语
        raw_dw = _read_attr(intent, "wallpaper_dual_world")
        if not isinstance(raw_dw, Mapping):
            _lock("visual_cue", f"Scene focus: {_compact_clause(visual_cue, 70 if is_narrow else 120)}")
    else:
        wallpaper_contrast_trim = ""
        _lock("visual_cue", f"Scene focus: {_compact_clause(visual_cue, 120 if is_narrow else 170)}")
    if clean_color:
        if not (wallpaper_contrast_trim and clean_color.lower() in wallpaper_contrast_trim.lower()):
            _lock("color_cue", f"Color palette: {clean_color}")
    if clean_hook and not _is_competing_cta_cue(clean_hook, cta_label):
        _lock("hook_cue", f"Creative focus: {clean_hook}")

    if spec_key in WIDE_SPEC_KEYS:
        _lock("wide_continuous_guard", _WIDE_CONTINUOUS_GUARD)
        if is_wallpaper:
            _lock("wide_ui_outside_guard", _WIDE_WALLPAPER_UI_OUTSIDE_GUARD)
        if headline:
            _lock("copy_lock", f'Headline "{headline}" and CTA button "{cta_label}" ({shape_desc}, {material_desc}, {cta_bg_hex})')
        else:
            _lock("copy_lock", f'CTA button "{cta_label}" ({shape_desc}, {material_desc}, {cta_bg_hex})')
    else:
        _lock(
            "narrow_cta_placement",
            _build_narrow_cta_placement(spec_key, shape_desc, material_desc, cta_bg_hex),
        )
        _lock("narrow_text_exclusivity", _NARROW_TEXT_EXCLUSIVITY)
        _lock("narrow_aspect_guard", _NARROW_ASPECT_GUARD)
        _lock("copy_lock", f'CTA label exact text "{cta_label}"')

    aspect_hint = _aspect_hint_for_render(spec_key, render_size, geometry_mode)
    trim_slots: list[_CompiledSlot] = []
    if wallpaper_contrast_trim:
        trim_slots.append(
            _CompiledSlot("wallpaper_contrast_detail", wallpaper_contrast_trim, locked=False, removable_order=4)
        )
    if aspect_hint:
        trim_slots.append(_CompiledSlot("safe_band_hint", aspect_hint, locked=False, removable_order=1))
    if references_master:
        trim_slots.append(
            _CompiledSlot(
                "master_anchor",
                "Keep identity, world palette, and lighting consistent with Ref 1 master image.",
                locked=False,
                removable_order=2,
            )
        )
    if not is_wallpaper and (camera_framing or subject_mode):
        meta_bits = []
        if camera_framing:
            meta_bits.append(f"{camera_framing} framing")
        if subject_mode:
            meta_bits.append(subject_mode)
        _lock("visual_framing", f"Framing: {', '.join(meta_bits)}")
    if not is_wallpaper and bg_stage:
        _lock("background_stage", f"Background stage: {_compact_clause(bg_stage, 120)}")
    if lighting_mood:
        trim_slots.append(
            _CompiledSlot(
                "secondary_atmosphere",
                f"Lighting: {_compact_clause(lighting_mood, 110)}.",
                locked=False,
                removable_order=3,
            )
        )
    if isinstance(props, (list, tuple)) and props:
        props_text = ", ".join(str(p).strip() for p in props[:3] if str(p).strip())
        if props_text:
            trim_slots.append(
                _CompiledSlot(
                    "secondary_environment",
                    f"Supporting accents: {props_text} arranged softly out of the focal text path.",
                    locked=False,
                    removable_order=5,
                )
            )
    extra_filler = _read_attr(intent, "secondary_filler")
    if isinstance(extra_filler, str) and extra_filler.strip():
        trim_slots.append(
            _CompiledSlot(
                "secondary_polish",
                extra_filler.strip(),
                locked=False,
                removable_order=6,
            )
        )

    return _SlotDraft(
        spec_key=spec_key,
        role=role,
        target_size=target_size,
        render_size=render_size,
        geometry_mode=geometry_mode,
        locked_slots=locked,
        trim_slots=trim_slots,
        required_locked_keys=tuple(required_keys),
        is_wallpaper=is_wallpaper,
        is_retail_or_bakery=is_retail_or_bakery,
        canonical_locked_defaults=canonical_defaults,
    )


def compile_prompt_set(
    intent: Any,
    snapshot: Any,
    *,
    category: CategorySpec | Any = None,
    target_sizes: Mapping[str, tuple[int, int]] | None = None,
    render_sizes: Mapping[str, tuple[int, int]] | None = None,
    geometry_mode: GeometryMode = "exact_ratio",
    style_spec: StyleSpec | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    provider_id: str = "generic",
    spec_keys: Sequence[str] = STANDARD_SPEC_KEYS,
    repairer: PromptAutoRepair | None = None,
    recommended_max_chars_override: int | None = None,
    hard_max_chars_override: int | None = None,
) -> tuple[RenderedPromptSet, PromptL1Report]:
    """校验上游血缘并编译完整 4 尺寸 ``RenderedPromptSet`` 与 ``PromptL1Report``。"""
    inspiration_run_id, snapshot_fp = verify_upstream_binding(intent, snapshot)
    recommended_max, hard_max = _resolve_budget(cta_presets)
    if recommended_max_chars_override is not None:
        recommended_max = int(recommended_max_chars_override)
    if hard_max_chars_override is not None:
        hard_max = int(hard_max_chars_override)
    auto_repair = repairer if repairer is not None else PromptAutoRepair()

    resolved_targets = dict(TARGET_SIZES)
    if target_sizes:
        resolved_targets.update({k: (int(v[0]), int(v[1])) for k, v in target_sizes.items()})
    resolved_renders = dict(resolved_targets)
    if render_sizes:
        resolved_renders.update({k: (int(v[0]), int(v[1])) for k, v in render_sizes.items()})

    specs: list[RenderedPromptSpec] = []
    all_repairs: list[AutoRepairRecord] = []
    all_blocking: list[str] = []
    all_warnings: list[str] = []
    max_rounds_used = 0

    for spec_key in spec_keys:
        target_size = resolved_targets[spec_key]
        render_size = resolved_renders.get(spec_key, target_size)
        references_master = spec_key != MASTER_SPEC_KEY
        draft = _build_draft_for_spec(
            intent=intent,
            category=category,
            spec_key=spec_key,
            target_size=target_size,
            render_size=render_size,
            geometry_mode=geometry_mode,
            style_spec=style_spec,
            cta_presets=cta_presets,
            references_master=references_master,
        )
        prompt_text, repairs, rounds_used, blocking = auto_repair.repair_draft(
            draft, hard_max_chars=hard_max
        )
        all_repairs.extend(repairs)
        all_blocking.extend(blocking)
        max_rounds_used = max(max_rounds_used, rounds_used)
        if len(prompt_text) > recommended_max:
            all_warnings.append(
                f"{spec_key}: 字符数 {len(prompt_text)} 超过推荐上限 {recommended_max}（未超硬上限 {hard_max}）"
            )

        role = "master" if spec_key == MASTER_SPEC_KEY else ("derived_narrow" if spec_key in NARROW_SPEC_KEYS else "derived_wide")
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
                    "no split-screen, no diptych, no duplicate hero, no black bars, no letterbox"
                    if spec_key in WIDE_SPEC_KEYS
                    else "no text outside button, no cropped top letters, no black borders, no letterbox"
                ),
                char_count=len(prompt_text),
                references_master=references_master,
                metadata={
                    "locked_slots": list(draft.required_locked_keys),
                    "recommended_max_chars": recommended_max,
                    "hard_max_chars": hard_max,
                    "inspiration_run_id": inspiration_run_id,
                    "snapshot_fingerprint": snapshot_fp,
                    "is_wallpaper": draft.is_wallpaper,
                },
            )
        )

    intent_id = str(_read_attr(intent, "intent_id", "") or "")
    intent_fp = str(_read_attr(intent, "fingerprint", "") or "")
    prompt_set = RenderedPromptSet(
        intent_id=intent_id,
        provider_id=provider_id,
        specs=tuple(specs),
        intent_fingerprint=intent_fp,
    )
    report = PromptL1Report(
        intent_id=intent_id,
        provider_id=provider_id,
        passed=len(all_blocking) == 0,
        blocking_issues=tuple(all_blocking),
        warnings=tuple(all_warnings),
        repairs=tuple(all_repairs),
        rounds_used=max_rounds_used,
    )
    return prompt_set, report


def render_prompt_set(
    intent: Any,
    snapshot: Any,
    category: CategorySpec | Any,
    target_sizes: Mapping[str, tuple[int, int]],
    *,
    geometry_mode: GeometryMode = "exact_ratio",
    style_spec: StyleSpec | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    provider_id: str = "generic",
    render_sizes: Mapping[str, tuple[int, int]] | None = None,
) -> RenderedPromptSet:
    """便捷渲染入口，支持 ``exact_ratio`` 与 ``safe_band_extract`` 两种几何模式。"""
    prompt_set, _report = compile_prompt_set(
        intent,
        snapshot,
        category=category,
        target_sizes=target_sizes,
        render_sizes=render_sizes,
        geometry_mode=geometry_mode,
        style_spec=style_spec,
        cta_presets=cta_presets,
        provider_id=provider_id,
        spec_keys=tuple(target_sizes.keys()),
    )
    return prompt_set
