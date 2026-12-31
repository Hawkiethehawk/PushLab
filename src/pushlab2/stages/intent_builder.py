"""Stage 3 总装：串联 3A–3C 并生成不可变 ``CreativeIntent`` 与追踪信封（Layer 2）。

设计说明：
- 严格对齐 ``core.contracts.CreativeIntent``（``frozen=True, extra="forbid"``），不捏造未定义字段；
- 通过 ``CreativeIntentEnvelope`` 与 ``safety_tags`` 完整透传 ``inspiration_run_id``、``snapshot_id``、
  ``snapshot_fingerprint``、``visual_cue``、``color_cue``、``hook_cue``、``wallpaper_dual_world``、
  ``copies_901_903``；
- 当 ``dual_world_mode == "high_contrast_screen_vs_ambient"`` 时自动生成高对比度双世界描述，
  绝不使用 ``match inside/outside`` 表达。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    AutoRepairRecord,
    CategorySpec,
    CopyPushItem,
    CreativeIntent,
    DualWorldSpec,
    PillarTrace,
    ReferencePoolSnapshot,
    RegionSpec,
    sha256_hex,
)
from pushlab2.stages.category import detect_dual_world_mode, get_monetization_mode, list_scene_candidates
from pushlab2.stages.copy_901_903 import CopyPoolLoader
from pushlab2.stages.creative_director import CreativeDirector
from pushlab2.stages.diversity_linter import BatchDiversityReport, auto_repair_batch_diversity
from pushlab2.stages.diversity_planner import DiversityPlan, DiversitySlot, plan_batch_diversity
from pushlab2.stages.inspiration import (
    DEFAULT_LIVE_RATIO,
    InspirationRun,
    InspirationSignal,
    run_inspiration_engine,
)
from pushlab2.stages.signal_sources import SignalRefreshService, load_inspiration_sources_config
from pushlab2.storage.repos import CreativeIntentRepo, InspirationSignalRepo

_DEFAULT_ACCESSIBLE_CTA_PALETTE: tuple[str, ...] = (
    "#1E40AF",
    "#0F5FA8",
    "#B45309",
    "#0F766E",
    "#7C2D12",
    "#4338CA",
)


class WallpaperDualWorld(BaseModel):
    """高对比度屏幕内外双世界描述（壁纸类专用，禁止使用 ``match inside/outside``）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: str = "high_contrast_screen_vs_ambient"
    inside_screen_desc: str
    outside_ambient_desc: str
    contrast_directive: str
    wide_device_orientation: str = "portrait"
    narrow_device_orientation: str = "landscape"


class CreativeIntentEnvelope(BaseModel):
    """围绕冻结 ``CreativeIntent`` 的 Stage 3 完整追踪信封（供 Stage 4/Wave 2 消费）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    intent: CreativeIntent
    inspiration_run_id: str
    snapshot_id: str
    snapshot_fingerprint: str
    diversity_slot: DiversitySlot
    visual_cue: str
    color_cue: str
    hook_cue: str
    wallpaper_dual_world: WallpaperDualWorld | None = None
    copies_901_903: tuple[CopyPushItem, ...]
    auto_repairs: tuple[AutoRepairRecord, ...] = ()

    @property
    def fingerprint(self) -> str:
        return self.intent.fingerprint


class BuiltIntentBatch(BaseModel):
    """Stage 3 批次总装产物。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    batch_id: str
    category_id: str
    region_code: str
    language_code: str
    set_count: int
    inspiration_run: InspirationRun
    diversity_plan: DiversityPlan
    diversity_report: BatchDiversityReport
    envelopes: tuple[CreativeIntentEnvelope, ...]
    intents: tuple[CreativeIntent, ...]
    auto_repairs: tuple[AutoRepairRecord, ...] = ()


def _resolve_cta_palette(category: CategorySpec) -> tuple[str, ...]:
    colors: list[str] = []
    if category.brand_cta_hex.strip().startswith("#"):
        colors.append(category.brand_cta_hex.strip().upper())
    for c in category.cta_palette:
        up = c.strip().upper()
        if up.startswith("#") and up not in colors:
            colors.append(up)
    if not colors:
        return _DEFAULT_ACCESSIBLE_CTA_PALETTE
    return tuple(colors)


def _split_wallpaper_scene_hint(prompt_hint: str, fallback_label: str) -> tuple[str, str]:
    """将壁纸场景 prompt_hint 干净拆为（屏内纯艺术画面, 屏外低饱和环境底幕），避免桌面/手机嵌套。"""
    hint = str(prompt_hint or "").strip()
    marker_patterns = (
        " glowing with ",
        " alive with ",
        " lit by ",
        " radiating ",
        " blazing with ",
    )
    low = hint.lower()
    for marker in marker_patterns:
        pos = low.find(marker)
        if pos != -1:
            outer_raw = hint[:pos].strip()
            inner_raw = hint[pos + len(marker) :].strip().rstrip(".,;")
    # 去掉屏外描述尾部的手机承载词，避免 "desk holding phone" 重复出现在屏内
            for tail in (
                " framing flagship phone",
                " holding phone",
                " supporting sleek phone",
                " cradling phone",
                " contrasting a sleek phone",
                " displaying flagship phone",
                " displaying phone",
                " flagship phone",
                " sleek phone",
                " phone",
            ):
                if outer_raw.lower().endswith(tail):
                    outer_raw = outer_raw[: -len(tail)].strip()
                    break
            for verb in (" framing", " holding", " supporting", " cradling", " contrasting a", " contrasting", " displaying"):
                if outer_raw.lower().endswith(verb):
                    outer_raw = outer_raw[: -len(verb)].strip()
                    break
            if inner_raw:
                return (
                    f"vivid 4K ultra-sharp {inner_raw}",
                    f"calm softly muted {outer_raw or 'neutral ambient surface'} with gentle bokeh",
                )
    clean_label = re.sub(r"[\u4e00-\u9fff]+", "", fallback_label).strip(" ()·-") or "luminous abstract horizon"
    return (
        f"vivid 4K ultra-sharp {clean_label}",
        "calm softly muted neutral ambient backdrop with gentle bokeh",
    )


def _build_wallpaper_dual_world(
    slot: DiversitySlot,
    scene_spec: Any,
    color_cue: str,
    *,
    background_stage: str = "",
    hero_detail: str = "",
    lighting_note: str = "",
) -> WallpaperDualWorld:
    hint = getattr(scene_spec, "prompt_hint", "") if scene_spec is not None else ""
    label = getattr(scene_spec, "label", slot.scene_label) if scene_spec is not None else slot.scene_label
    lighting = str(getattr(scene_spec, "lighting", "") or "").strip() if scene_spec is not None else ""
    if hero_detail.strip():
        inside_desc = re.sub(r"^(?:vivid\s+)?(?:4K\s+)?inside\s+the\s+screen,?\s*", "", hero_detail.strip(), flags=re.IGNORECASE)
        inside_desc = re.sub(r"^(?:vivid\s+)?(?:4K\s+)?(?:a|an)\s+4K\s+", "a ", inside_desc, flags=re.IGNORECASE)
        inside_desc = re.sub(r"\s+", " ", inside_desc).strip(" ,.;")
        if not re.match(r"^(?:vivid\s+)?4K\b", inside_desc, flags=re.IGNORECASE):
            inside_desc = f"vivid 4K {inside_desc}"
    else:
        inside_desc, _ = _split_wallpaper_scene_hint(hint, label)
    if background_stage.strip():
        outside_desc = background_stage.strip()
    else:
        _, outside_desc = _split_wallpaper_scene_hint(hint, label)
    directive_parts: list[str] = []
    if lighting_note.strip():
        directive_parts.append(lighting_note.strip().rstrip(".,;"))
    elif lighting:
        directive_parts.append(lighting.rstrip(".,;"))
    else:
        directive_parts.append("separate the crisp glowing 4K display from the rich styled stage via complementary color temperature and depth")
    if color_cue.strip() and color_cue.strip().lower() not in " ".join(directive_parts).lower():
        directive_parts.append(color_cue.strip().rstrip(".,;"))
    return WallpaperDualWorld(
        mode="high_contrast_screen_vs_ambient",
        inside_screen_desc=inside_desc,
        outside_ambient_desc=outside_desc,
        contrast_directive="; ".join(directive_parts),
        wide_device_orientation="portrait",
        narrow_device_orientation="landscape",
    )


def build_creative_intents(
    *,
    batch_id: str,
    category: CategorySpec,
    region: RegionSpec,
    snapshot: ReferencePoolSnapshot,
    config_loader: ConfigLoader,
    set_count: int,
    copy_pool_loader: CopyPoolLoader | None = None,
    intent_repo: CreativeIntentRepo | None = None,
    signal_repo: InspirationSignalRepo | None = None,
    live_ratio: float = DEFAULT_LIVE_RATIO,
    external_signals: Sequence[InspirationSignal] = (),
    dual_world_mode: str | None = None,
    min_hamming: int = 4,
    max_headline_jaccard: float = 0.35,
    copy_seed_overrides: Mapping[int, Mapping[str, Any]] | None = None,
    use_llm_director: bool = False,
    auto_refresh_signals: bool = False,
    http_client: Any = None,
    vault: Any = None,
    persist: bool = False,
    now: datetime | None = None,
) -> BuiltIntentBatch:
    """倒置重排后的 Stage 3 总装：3A 6维骨架 → 3B 多源灵感刷新与风格感知混合双轨创意总监 → 3C 去重与冻结。"""
    if set_count < 1:
        raise ValueError("set_count 必须 >= 1")

    lang = region.language_code.upper()
    mode = get_monetization_mode(category)
    cp_loader = copy_pool_loader or CopyPoolLoader(config_loader.config_dir)
    copy_pool = cp_loader.load(lang)
    styles_map = {s.style_id: s for s in config_loader.load_styles().styles}
    resolved_dual_mode = dual_world_mode or detect_dual_world_mode(category)
    is_wallpaper = resolved_dual_mode == "high_contrast_screen_vs_ambient"

    # 3A: 先规划 6 层正交多样性骨架 + 跨批次冷却账本（让灵感与舞台感知每套风格/色板/机位/主体）
    diversity_plan = plan_batch_diversity(
        category,
        lang,
        config_loader,
        set_count=set_count,
        intent_repo=intent_repo,
        exclude_batch_id=batch_id,
        min_hamming=min_hamming,
    )

    # 3B-1: 先读库判 TTL 并按需刷新多源灵感（断网/无 Key 自动降级常青）
    merged_external: list[InspirationSignal] = list(external_signals)
    if auto_refresh_signals or signal_repo is not None:
        refresher = SignalRefreshService(
            config_loader.config_dir,
            http_client=http_client,
            vault=vault,
        )
        refresh_res = refresher.ensure_fresh_signals(
            category,
            region,
            snapshot,
            signal_repo=signal_repo,
            allow_network=auto_refresh_signals,
            now=now,
        )
        merged_external.extend(refresh_res.active_signals)

    # 3B-2: 风格感知四支柱灵感切片
    inspiration_run = run_inspiration_engine(
        category,
        region,
        snapshot,
        set_count=set_count,
        live_ratio=live_ratio,
        external_signals=merged_external,
        diversity_slots=diversity_plan.slots,
        now=now,
        signal_repo=signal_repo if persist else None,
    )

    # 3B-3: 混合双轨创意总监（1 次批量 LLM JSON -> 失败自动按套回退本地风格舞台确定性引擎）
    scene_candidates = list_scene_candidates(category, min_count=8, max_count=12)
    scene_label_map = {sc.scene_id: sc.label for sc in scene_candidates}
    scene_spec_map = {sc.scene_id: sc for sc in category.scenes}
    scene_hint_map = {
        sc.scene_id: (scene_spec_map[sc.scene_id].prompt_hint.strip() if sc.scene_id in scene_spec_map and scene_spec_map[sc.scene_id].prompt_hint.strip() else sc.scene_id.replace("_", " "))
        for sc in scene_candidates
    }
    sources_cfg = load_inspiration_sources_config(config_loader.config_dir)
    director = CreativeDirector(
        sources_cfg.llm_director,
        copy_pool_loader=cp_loader,
        http_client=http_client,
        vault=vault,
    )
    directed_batch = director.synthesize_batch(
        category=category,
        region=region,
        slots=diversity_plan.slots,
        styles_map=styles_map,
        scene_hint_map=scene_hint_map,
        inspiration_items=inspiration_run.items,
        active_signals=inspiration_run.active_signals,
        is_wallpaper=is_wallpaper,
        use_llm=use_llm_director,
        copy_seed_overrides=copy_seed_overrides,
    )

    # 3C: 整批多样性 L1 Lint 与 D8 AutoDiversityRepair（<=3 轮，自然语言候选池，零 vXX 后缀）
    fallback_headlines_list: list[str] = []
    fallback_ctas_list: list[str] = []
    packs = cp_loader.load_category_packs()
    if packs is not None:
        cat_pack = (packs.category_packs.get(category.category_id) or {}).get(lang)
        fam_key = "finance_reward" if (mode == "reward" and category.family not in packs.family_packs) else category.family
        fam_pack = (packs.family_packs.get(fam_key) or {}).get(lang) or (packs.family_packs.get("default") or {}).get(lang)
        for pk in (cat_pack, fam_pack):
            if pk is None:
                continue
            for hl in pk.headlines_906:
                if hl not in fallback_headlines_list:
                    fallback_headlines_list.append(hl)
            for ct in pk.ctas:
                if ct not in fallback_ctas_list:
                    fallback_ctas_list.append(ct)
    for angle_map in copy_pool.copy_angles.values():
        for entry in angle_map.get(mode, ()):
            if entry.headline not in fallback_headlines_list:
                fallback_headlines_list.append(entry.headline)
    for ct in copy_pool.fallback_ctas.get(mode, ()):
        if ct not in fallback_ctas_list:
            fallback_ctas_list.append(ct)

    repaired_slots, repaired_copies_906, diversity_report = auto_repair_batch_diversity(
        diversity_plan.slots,
        [d.copy_906 for d in directed_batch.items],
        style_pool=diversity_plan.style_pool,
        scene_pool=diversity_plan.scene_pool,
        cta_pair_pool=diversity_plan.cta_pair_pool,
        scene_labels=scene_label_map,
        fallback_ctas=tuple(fallback_ctas_list),
        fallback_openers=copy_pool.fallback_openers.get(mode, ()),
        fallback_headlines=tuple(fallback_headlines_list),
        min_hamming=min_hamming,
        max_headline_jaccard=max_headline_jaccard,
    )

    cta_palette = _resolve_cta_palette(category)

    envelopes: list[CreativeIntentEnvelope] = []
    intents: list[CreativeIntent] = []
    all_repairs: list[AutoRepairRecord] = [*diversity_report.repairs]

    for idx in range(set_count):
        slot = repaired_slots[idx]
        insp_item = inspiration_run.items[idx]
        directed = directed_batch.items[idx]
        copy_906 = repaired_copies_906[idx]
        all_repairs.extend(directed.repairs)

        wallpaper_dw: WallpaperDualWorld | None = None
        selected_scene = scene_spec_map.get(slot.scene_id)
        aligned_visual_cue = insp_item.visual_cue
        if is_wallpaper:
            wallpaper_dw = _build_wallpaper_dual_world(
                slot,
                selected_scene,
                insp_item.color_cue,
                background_stage=directed.background_stage,
                hero_detail=directed.hero_scene_detail,
                lighting_note=directed.lighting_palette_note,
            )
            aligned_visual_cue = f"{wallpaper_dw.inside_screen_desc} set against {wallpaper_dw.outside_ambient_desc}"
            dual_world = DualWorldSpec(
                primary_world=wallpaper_dw.inside_screen_desc,
                contrast_world=wallpaper_dw.outside_ambient_desc,
                setting_description=wallpaper_dw.contrast_directive,
                lighting_mood=directed.lighting_palette_note,
                color_palette=(cta_palette[idx % len(cta_palette)], "#F8FAFC", "#0F172A"),
                hero_subject="modern edge-to-edge punch-hole smartphone showcasing vibrant 4K artwork (portrait wide, horizontal landscape narrow)",
                supporting_props=(),
                pose_profile=slot.pose_profile,
                camera_framing=slot.camera_framing,
                subject_mode=slot.subject_mode,
                background_stage=directed.background_stage,
                creative_source=directed.creative_source,
            )
        else:
            dual_world = DualWorldSpec(
                primary_world=directed.hero_scene_detail or scene_hint_map.get(slot.scene_id, slot.scene_id.replace("_", " ")),
                contrast_world="",
                setting_description=directed.background_stage,
                lighting_mood=directed.lighting_palette_note,
                color_palette=(cta_palette[idx % len(cta_palette)], "#FFFFFF"),
                hero_subject=directed.hero_scene_detail or insp_item.evidence_focus.excerpt,
                supporting_props=(),
                pose_profile=slot.pose_profile,
                camera_framing=slot.camera_framing,
                subject_mode=slot.subject_mode,
                background_stage=directed.background_stage,
                creative_source=directed.creative_source,
            )

        trace = PillarTrace(
            pillar_id=insp_item.pillar_trace.pillar_id,
            label=insp_item.pillar_trace.label,
            angle=slot.copy_angle,
            source_app_ids=insp_item.pillar_trace.source_app_ids,
            signal_ids=(*insp_item.signal_ids, f"run:{inspiration_run.inspiration_run_id}"),
        )

        safety_tags: list[str] = [
            f"inspiration_run_id:{inspiration_run.inspiration_run_id}",
            f"snapshot_id:{snapshot.snapshot_id}",
            f"snapshot_fingerprint:{snapshot.snapshot_hash}",
            f"monetization_mode:{mode}",
            f"source_mix:{insp_item.source_mix}",
            f"creative_source:{directed.creative_source}",
        ]
        if directed.model_used:
            safety_tags.append(f"llm_model:{directed.model_used}")
        if wallpaper_dw is not None:
            safety_tags.append(f"dual_world_mode:{wallpaper_dw.mode}")

        intent_id = (
            f"int_{batch_id}_{slot.set_index:02d}_"
            f"{sha256_hex(f'{batch_id}|{slot.set_index}|{snapshot.snapshot_hash}')[:8]}"
        )
        intent = CreativeIntent(
            intent_id=intent_id,
            batch_id=batch_id,
            set_index=slot.set_index,
            category_id=category.category_id,
            region_code=region.region_code.upper(),
            language_code=lang,
            style_id=slot.art_style_id,
            pillar_trace=trace,
            dual_world=dual_world,
            diversity_signature=slot.to_signature(),
            copy_906=copy_906,
            copy_pushes=directed.copy_pushes,
            cta_shape_id=slot.cta_shape_id,
            cta_material_id=slot.cta_material_id,
            cta_bg_hex=cta_palette[idx % len(cta_palette)],
            cta_text_hex="#FFFFFF",
            safety_tags=tuple(safety_tags),
            inspiration_run_id=inspiration_run.inspiration_run_id,
            snapshot_id=snapshot.snapshot_id,
            snapshot_fingerprint=snapshot.fingerprint,
            visual_cue=aligned_visual_cue,
            color_cue=insp_item.color_cue,
            hook_cue=insp_item.hook_cue,
            wallpaper_dual_world=wallpaper_dw.model_dump(mode="json") if wallpaper_dw is not None else None,
        ).with_fingerprint()

        if persist and intent_repo is not None:
            intent = intent_repo.save(intent)

        intents.append(intent)
        envelopes.append(
            CreativeIntentEnvelope(
                intent=intent,
                inspiration_run_id=inspiration_run.inspiration_run_id,
                snapshot_id=snapshot.snapshot_id,
                snapshot_fingerprint=snapshot.snapshot_hash,
                diversity_slot=slot,
                visual_cue=aligned_visual_cue,
                color_cue=insp_item.color_cue,
                hook_cue=insp_item.hook_cue,
                wallpaper_dual_world=wallpaper_dw,
                copies_901_903=directed.copy_pushes,
                auto_repairs=tuple([*directed.repairs, *diversity_report.repairs]),
            )
        )

    return BuiltIntentBatch(
        batch_id=batch_id,
        category_id=category.category_id,
        region_code=region.region_code.upper(),
        language_code=lang,
        set_count=set_count,
        inspiration_run=inspiration_run,
        diversity_plan=diversity_plan.model_copy(update={"slots": tuple(repaired_slots)}),
        diversity_report=diversity_report,
        envelopes=tuple(envelopes),
        intents=tuple(intents),
        auto_repairs=tuple(all_repairs),
    )
