"""Stage 3A：四支柱持续灵感信号引擎（Layer 2）。

四大支柱：
1. ``region_culture``：来自 ``RegionSpec``（语境、色调、货币与本地节奏）；
2. ``category_dna``：来自冻结的 ``ReferencePoolSnapshot`` 与品类配置；
3. ``pop_trope``：热点梗/视觉趋势（默认 7 天 TTL）；
4. ``competitor_dna``：竞品表现切片（默认 21 天 TTL）。

特征：
- 默认 ``live_ratio=0.65`` 混合 ``live_4pillar`` 与 ``evergreen_baseline``；
- 将多应用的多张截图均匀切片为 ``EvidenceFocus``，防止 10–20 套素材只盯着同一张截图；
- 零虚构付费调用，全部基于本地冻结快照与带 TTL 的信号确定性运行。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pushlab2.core.contracts import (
    CategorySpec,
    PillarTrace,
    ReferencePoolSnapshot,
    RegionSpec,
    sha256_hex,
    utc_now_iso,
)
from pushlab2.stages.category import list_scene_candidates
from pushlab2.stages.reference_pool import extract_master_reference_paths
from pushlab2.storage.repos import InspirationSignalRepo

POP_TROPE_TTL_DAYS = 7
COMPETITOR_DNA_TTL_DAYS = 21
DEFAULT_LIVE_RATIO = 0.65

PillarKind = Literal["region_culture", "category_dna", "pop_trope", "competitor_dna"]
SourceMix = Literal["live_4pillar", "evergreen_baseline"]


class InspirationSignal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    signal_id: str
    pillar: PillarKind
    label: str
    summary: str
    angle: str
    ttl_days: int = Field(ge=1)
    created_at: str = Field(default_factory=utc_now_iso)
    expired: bool = False
    source_app_ids: tuple[str, ...] = ()
    metadata: dict[str, object] = Field(default_factory=dict)


class EvidenceFocus(BaseModel):
    """切片后的单套灵感焦点（确保跨应用、跨截图轮转）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    focus_id: str
    app_id: str
    app_title: str
    screenshot_path: str
    screenshot_index: int = Field(ge=0)
    element_focus: Literal["background", "hero", "cta", "copy"]
    excerpt: str


class InspirationItem(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    set_index: int = Field(ge=1)
    source_mix: SourceMix
    pillar_trace: PillarTrace
    evidence_focus: EvidenceFocus
    visual_cue: str
    color_cue: str
    hook_cue: str
    signal_ids: tuple[str, ...] = ()


class InspirationRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    inspiration_run_id: str
    snapshot_id: str
    snapshot_fingerprint: str
    category_id: str
    region_code: str
    language_code: str
    live_ratio: float = Field(ge=0.0, le=1.0)
    live_count: int = Field(ge=0)
    evergreen_count: int = Field(ge=0)
    active_signals: tuple[InspirationSignal, ...] = ()
    expired_signal_ids: tuple[str, ...] = ()
    items: tuple[InspirationItem, ...] = ()
    created_at: str = Field(default_factory=utc_now_iso)


def _parse_iso(ts: str) -> datetime | None:
    try:
        normalized = ts.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_expired(signal: InspirationSignal, now: datetime) -> bool:
    dt = _parse_iso(signal.created_at)
    if dt is None:
        return False
    return now > (dt + timedelta(days=signal.ttl_days))


def _collect_screenshot_slices(snapshot: ReferencePoolSnapshot) -> list[EvidenceFocus]:
    """从快照中的全部应用收集截图并切片为可均匀轮转的焦点列表。"""
    elements: tuple[Literal["background", "hero", "cta", "copy"], ...] = (
        "background",
        "hero",
        "cta",
        "copy",
    )
    per_app_lists: list[list[EvidenceFocus]] = []
    for app in snapshot.apps:
        shots: list[str] = []
        raw_shots = app.metadata.get("screenshot_paths") or app.metadata.get("screenshots") or []
        if isinstance(raw_shots, (list, tuple)):
            shots.extend(str(s).strip() for s in raw_shots if str(s).strip())
        if not shots:
            raw_masters = app.metadata.get("master_reference_paths") or []
            if isinstance(raw_masters, (list, tuple)):
                shots.extend(str(s).strip() for s in raw_masters if str(s).strip())
        if not shots:
            shots = [f"evidence://{app.app_id}/primary"]

        app_slices: list[EvidenceFocus] = []
        ev_map = {
            "background": app.evidence.visual_motif or app.summary or app.title,
            "hero": app.evidence.proof_point or app.title,
            "cta": app.evidence.action_cue or app.title,
            "copy": app.evidence.hook or app.title,
        }
        for s_idx, shot in enumerate(shots):
            el = elements[s_idx % len(elements)]
            fid = sha256_hex(f"{app.app_id}|{s_idx}|{shot}|{el}")[:12]
            app_slices.append(
                EvidenceFocus(
                    focus_id=f"focus_{fid}",
                    app_id=app.app_id,
                    app_title=app.title,
                    screenshot_path=shot,
                    screenshot_index=s_idx,
                    element_focus=el,
                    excerpt=ev_map[el],
                )
            )
        per_app_lists.append(app_slices)

    # 轮询交错合并（App0[0], App1[0], App2[0], App0[1], App1[1], ...），防止连续盯同一应用/截图
    interleaved: list[EvidenceFocus] = []
    max_len = max((len(lst) for lst in per_app_lists), default=0)
    for idx in range(max_len):
        for lst in per_app_lists:
            if idx < len(lst):
                interleaved.append(lst[idx])

    if not interleaved:
        fallback_paths = extract_master_reference_paths(snapshot)
        fallback_path = fallback_paths[0] if fallback_paths else f"evidence://{snapshot.snapshot_id}/0"
        interleaved.append(
            EvidenceFocus(
                focus_id="focus_fallback_0",
                app_id="pool_default",
                app_title=snapshot.category_id,
                screenshot_path=fallback_path,
                screenshot_index=0,
                element_focus="hero",
                excerpt=snapshot.category_id,
            )
        )
    return interleaved


def _build_default_signals(
    category: CategorySpec,
    region: RegionSpec,
    snapshot: ReferencePoolSnapshot,
    now_iso: str,
) -> list[InspirationSignal]:
    app_ids = tuple(a.app_id for a in snapshot.apps)
    primary_app = snapshot.apps[0] if snapshot.apps else None
    signals: list[InspirationSignal] = [
        InspirationSignal(
            signal_id=f"sig_region_{region.region_code.lower()}",
            pillar="region_culture",
            label=f"{region.display_name} Cultural Tone",
            summary=region.cultural_tone or region.display_name,
            angle=region.visual_notes or "local visual clarity",
            ttl_days=90,
            created_at=now_iso,
            source_app_ids=(),
        ),
        InspirationSignal(
            signal_id=f"sig_dna_{category.category_id}_{snapshot.snapshot_hash[:8]}",
            pillar="category_dna",
            label=f"{category.display_name} Core DNA",
            summary=(primary_app.evidence.visual_motif if primary_app else category.description),
            angle=(primary_app.evidence.hook if primary_app else "clear instant value"),
            ttl_days=60,
            created_at=now_iso,
            source_app_ids=app_ids,
        ),
        InspirationSignal(
            signal_id=f"sig_trope_{category.category_id}_weekly",
            pillar="pop_trope",
            label="Weekly Visual Rhythm",
            summary="Clean foreground-background depth pop with single clear focal prop",
            angle="instant_thrill",
            ttl_days=POP_TROPE_TTL_DAYS,
            created_at=now_iso,
            source_app_ids=app_ids[:2],
        ),
        InspirationSignal(
            signal_id=f"sig_comp_{category.category_id}_21d",
            pillar="competitor_dna",
            label="Competitor Snapshot Motif",
            summary=(primary_app.evidence.proof_point if primary_app else "concise visual payoff"),
            angle=(primary_app.evidence.action_cue if primary_app else "fresh_drop"),
            ttl_days=COMPETITOR_DNA_TTL_DAYS,
            created_at=now_iso,
            source_app_ids=app_ids,
        ),
    ]
    return signals


def run_inspiration_engine(
    category: CategorySpec,
    region: RegionSpec,
    snapshot: ReferencePoolSnapshot,
    *,
    set_count: int,
    live_ratio: float = DEFAULT_LIVE_RATIO,
    external_signals: Sequence[InspirationSignal] = (),
    diversity_slots: Sequence[object] = (),
    now: datetime | None = None,
    signal_repo: InspirationSignalRepo | None = None,
) -> InspirationRun:
    """运行 Stage 3A 四支柱灵感引擎，输出 ``set_count`` 条均匀切片的灵感项。"""
    if set_count < 1:
        raise ValueError("set_count 必须 >= 1")
    clamped_ratio = max(0.0, min(1.0, float(live_ratio)))
    current_dt = now or datetime.now(timezone.utc)
    now_iso = current_dt.isoformat()

    candidate_signals = [
        *_build_default_signals(category, region, snapshot, now_iso),
        *external_signals,
    ]
    active_signals: list[InspirationSignal] = []
    expired_ids: list[str] = []
    for sig in candidate_signals:
        if sig.expired or _is_expired(sig, current_dt):
            expired_ids.append(sig.signal_id)
        else:
            active_signals.append(sig)

    # 若外部提供的 pop_trope / competitor_dna 均过期，仍然保障有常青基准可回退
    by_pillar: dict[PillarKind, list[InspirationSignal]] = {
        "region_culture": [],
        "category_dna": [],
        "pop_trope": [],
        "competitor_dna": [],
    }
    for sig in active_signals:
        by_pillar[sig.pillar].append(sig)

    slices = _collect_screenshot_slices(snapshot)
    scenes = list_scene_candidates(category, min_count=8, max_count=12)
    scene_hint_map = {sc.scene_id: sc.prompt_hint.strip() for sc in category.scenes if sc.prompt_hint.strip()}

    live_target = round(set_count * clamped_ratio)
    items: list[InspirationItem] = []

    color_cues = (
        "crisp warm-cool contrast with clean bright focal accent",
        "luminous jewel highlight over softly muted backdrop",
        "sunlit vibrant accent paired with calm neutral depth",
        "fresh duotone harmony with high foreground pop",
        "rich saturated hero prop against airy tinted sweep",
    )

    _palette_color_map = {
        "warm": "warm coral-amber, golden marigold, and sunlit terracotta accents",
        "cool": "electric cobalt, glacial cyan, and deep indigo accents",
        "pastel": "luminous lavender, mint-aqua, and soft peach accents",
        "vivid": "punchy crimson, radiant cyan, and bright canary-yellow contrast",
        "jewel": "rich emerald, royal sapphire, and dazzling amethyst highlights",
        "earthy": "warm ochre, sage jade, and sunlit bronze tones",
    }

    for idx in range(set_count):
        set_number = idx + 1
        use_live = idx < live_target and (
            bool(by_pillar["pop_trope"]) or bool(by_pillar["competitor_dna"])
        )
        source_mix: SourceMix = "live_4pillar" if use_live else "evergreen_baseline"
        focus = slices[idx % len(slices)]
        slot = diversity_slots[idx] if idx < len(diversity_slots) else None
        slot_scene_id = str(getattr(slot, "scene_id", "") or "")
        scene = next((sc for sc in scenes if sc.scene_id == slot_scene_id), scenes[idx % len(scenes)])
        palette_key = str(getattr(slot, "palette_key", "") or "")

        chosen_signals: list[InspirationSignal] = []
        if by_pillar["region_culture"]:
            chosen_signals.append(by_pillar["region_culture"][idx % len(by_pillar["region_culture"])])
        if by_pillar["category_dna"]:
            chosen_signals.append(by_pillar["category_dna"][idx % len(by_pillar["category_dna"])])
        if use_live:
            if by_pillar["pop_trope"]:
                chosen_signals.append(by_pillar["pop_trope"][idx % len(by_pillar["pop_trope"])])
            if by_pillar["competitor_dna"]:
                chosen_signals.append(by_pillar["competitor_dna"][idx % len(by_pillar["competitor_dna"])])

        lead_pillar = chosen_signals[-1] if chosen_signals else None
        pillar_id = lead_pillar.pillar if lead_pillar else "category_dna"
        pillar_label = lead_pillar.label if lead_pillar else category.display_name
        pillar_angle = lead_pillar.angle if lead_pillar else scene.scene_id
        signal_ids = tuple(s.signal_id for s in chosen_signals)

        scene_english_desc = scene_hint_map.get(scene.scene_id) or scene.scene_id.replace("_", " ")
        visual_cue = f"{scene_english_desc}; focus on {focus.element_focus}: {focus.excerpt}"
        color_cue = _palette_color_map.get(palette_key) or color_cues[idx % len(color_cues)]
        hook_cue = f"{pillar_angle}".strip()

        items.append(
            InspirationItem(
                set_index=set_number,
                source_mix=source_mix,
                pillar_trace=PillarTrace(
                    pillar_id=pillar_id,
                    label=pillar_label,
                    angle=pillar_angle,
                    source_app_ids=(focus.app_id,),
                    signal_ids=signal_ids,
                ),
                evidence_focus=focus,
                visual_cue=visual_cue,
                color_cue=color_cue,
                hook_cue=hook_cue,
                signal_ids=signal_ids,
            )
        )

    live_count = sum(1 for item in items if item.source_mix == "live_4pillar")
    evergreen_count = set_count - live_count
    run_digest = sha256_hex(
        f"{snapshot.snapshot_hash}|{category.category_id}|{region.region_code}|{set_count}|{clamped_ratio}|{now_iso}"
    )[:12]
    run_id = f"insp_{category.category_id}_{region.region_code.lower()}_{run_digest}"

    if signal_repo is not None:
        for sig in active_signals:
            signal_repo.save(
                signal_id=f"{run_id}_{sig.signal_id}",
                snapshot_id=snapshot.snapshot_id,
                category_id=category.category_id,
                region_code=region.region_code.upper(),
                language_code=region.language_code.upper(),
                pillar_id=sig.pillar,
                angle=sig.angle,
                payload={
                    "label": sig.label,
                    "summary": sig.summary,
                    "ttl_days": sig.ttl_days,
                    "source_app_ids": list(sig.source_app_ids),
                    "metadata": dict(sig.metadata),
                },
            )

    return InspirationRun(
        inspiration_run_id=run_id,
        snapshot_id=snapshot.snapshot_id,
        snapshot_fingerprint=snapshot.snapshot_hash,
        category_id=category.category_id,
        region_code=region.region_code.upper(),
        language_code=region.language_code.upper(),
        live_ratio=clamped_ratio,
        live_count=live_count,
        evergreen_count=evergreen_count,
        active_signals=tuple(active_signals),
        expired_signal_ids=tuple(expired_ids),
        items=tuple(items),
        created_at=now_iso,
    )
