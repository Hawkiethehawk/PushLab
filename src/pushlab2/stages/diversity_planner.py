"""Stage 3C：6 层反同质化正交多样性矩阵规划器与冷却账本（Layer 2）。

规划 ``N × 6`` 整批正交矩阵（面向 10–20 套批次）：
1. ``art_style_id``（来自 ``ConfigLoader.list_styles_for_category``，8+2 与语言彻底解耦）
2. ``subject_mode``（纯物件主角 ``pure_object_hero`` 严格落在 35%–45% 区间，防止人脸疲劳）
3. ``scene_id``（品类 8–12 个不重复场景）
4. ``camera_framing``
5. ``cta_shape_material``（5×5 = 25 种形态×材质组合）
6. ``copy_angle``（6 大文案角度）

硬约束：
- 相邻两套绝不使用相同的 ``art_style_id``；
- 批次内 ``(art_style_id, scene_id)`` 与 ``(art_style_id, cta_shape_material)`` 100% 唯一；
- 任意两套 6 维汉明距离尽可能 >= 4（并通过冷却账本避开近 3 批高频组合）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import CategorySpec, CreativeIntent, DiversitySignature, sha256_hex
from pushlab2.stages.category import SceneCandidate, list_scene_candidates
from pushlab2.storage.repos import CreativeIntentRepo

SUBJECT_MODES: tuple[str, ...] = (
    "pure_object_hero",
    "character_action",
    "hands_interaction",
    "environmental_story",
)

CAMERA_FRAMINGS: tuple[str, ...] = (
    "close_up_hero",
    "three_quarter_mid",
    "overhead_flatlay",
    "wide_establishing",
    "low_angle_dynamic",
    "eye_level_balanced",
)

COPY_ANGLES: tuple[str, ...] = (
    "curiosity",
    "instant_thrill",
    "fresh_drop",
    "light_challenge",
    "calm_ritual",
    "reward_hook",
)

_SUBJECT_TO_POSE: dict[str, str] = {
    "pure_object_hero": "object_hero_solo",
    "character_action": "three_quarter_action",
    "hands_interaction": "top_down_hands",
    "environmental_story": "side_profile_stride",
}


class DiversitySlot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    set_index: int = Field(ge=1)
    art_style_id: str
    subject_mode: str
    scene_id: str
    scene_label: str
    camera_framing: str
    cta_shape_id: str
    cta_material_id: str
    copy_angle: str
    pose_profile: str
    palette_key: str

    @property
    def cta_shape_material(self) -> str:
        return f"{self.cta_shape_id}:{self.cta_material_id}"

    def as_6tuple(self) -> tuple[str, str, str, str, str, str]:
        return (
            self.art_style_id,
            self.subject_mode,
            self.scene_id,
            self.camera_framing,
            self.cta_shape_material,
            self.copy_angle,
        )

    def to_signature(self) -> DiversitySignature:
        return DiversitySignature(
            style_id=self.art_style_id,
            pillar_id=self.copy_angle,
            scene_hash=sha256_hex(self.scene_id)[:12],
            cta_shape_id=self.cta_shape_id,
            cta_material_id=self.cta_material_id,
            palette_key=self.palette_key,
            pose_profile=self.pose_profile,
            composition_tag=f"{self.subject_mode}|{self.camera_framing}",
        )


class DiversityPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    category_id: str
    language_code: str
    set_count: int = Field(ge=1)
    pure_object_hero_ratio: float = Field(ge=0.0, le=1.0)
    cooldown_batches_checked: int = Field(ge=0)
    cooldown_history_count: int = Field(ge=0)
    slots: tuple[DiversitySlot, ...]
    style_pool: tuple[str, ...]
    scene_pool: tuple[str, ...]
    cta_pair_pool: tuple[str, ...]


class CooldownLedger:
    """基于 ``CreativeIntentRepo.recent_for_cooldown`` 的跨批次冷却账本。"""

    def __init__(self, intent_repo: CreativeIntentRepo | None = None) -> None:
        self._repo = intent_repo

    def load_recent(
        self,
        category_id: str,
        language_code: str,
        *,
        recent_batches: int = 3,
        exclude_batch_id: str | None = None,
    ) -> list[CreativeIntent]:
        if self._repo is None or recent_batches <= 0:
            return []
        return self._repo.recent_for_cooldown(
            category_id,
            language_code.upper(),
            recent_batches=recent_batches,
            exclude_batch_id=exclude_batch_id,
        )

    @staticmethod
    def build_penalties(
        recent_intents: Sequence[CreativeIntent],
    ) -> tuple[Counter[str], Counter[str], Counter[str], Counter[tuple[str, str]]]:
        style_counts: Counter[str] = Counter()
        scene_hash_counts: Counter[str] = Counter()
        cta_pair_counts: Counter[str] = Counter()
        style_scene_counts: Counter[tuple[str, str]] = Counter()
        for intent in recent_intents:
            sig = intent.diversity_signature
            style_counts[sig.style_id] += 1
            scene_hash_counts[sig.scene_hash] += 1
            cta_pair_counts[f"{sig.cta_shape_id}:{sig.cta_material_id}"] += 1
            style_scene_counts[(sig.style_id, sig.scene_hash)] += 1
        return style_counts, scene_hash_counts, cta_pair_counts, style_scene_counts


def hamming_distance_6(a: DiversitySlot, b: DiversitySlot) -> int:
    """计算两套 6 维多样性槽位的汉明距离（0–6）。"""
    return sum(1 for x, y in zip(a.as_6tuple(), b.as_6tuple(), strict=True) if x != y)


def _build_subject_schedule(set_count: int) -> list[str]:
    """构建满足 ``pure_object_hero`` 占比 35%–45% 的均衡主体模式序列。"""
    pure_target = round(set_count * 0.40)
    # 针对 N>=5 严格卡住 [ceil(0.35*N), floor(0.45*N)] 区间
    if set_count >= 5:
        low = int((set_count * 35 + 99) // 100)
        high = int((set_count * 45) // 100)
        if low <= high:
            pure_target = max(low, min(high, pure_target))

    non_pure = [m for m in SUBJECT_MODES if m != "pure_object_hero"]
    pure_positions: set[int] = set()
    if pure_target > 0:
        for k in range(pure_target):
            pos = int(round(k * set_count / pure_target)) % set_count
            while pos in pure_positions:
                pos = (pos + 1) % set_count
            pure_positions.add(pos)

    schedule: list[str] = []
    np_idx = 0
    for idx in range(set_count):
        if idx in pure_positions:
            schedule.append("pure_object_hero")
        else:
            schedule.append(non_pure[np_idx % len(non_pure)])
            np_idx += 1
    return schedule


def _scene_label_map(scenes: Sequence[SceneCandidate]) -> dict[str, str]:
    return {s.scene_id: s.label for s in scenes}


def plan_batch_diversity(
    category: CategorySpec,
    language_code: str,
    config_loader: ConfigLoader,
    *,
    set_count: int,
    intent_repo: CreativeIntentRepo | None = None,
    exclude_batch_id: str | None = None,
    palette_keys: Sequence[str] = ("warm", "cool", "pastel", "vivid", "jewel", "earthy"),
    min_hamming: int = 4,
    recent_batches: int | None = None,
) -> DiversityPlan:
    """规划整批 ``N × 6`` 正交多样性矩阵并接入跨批次冷却账本。"""
    if set_count < 1:
        raise ValueError("set_count 必须 >= 1")

    styles = config_loader.list_styles_for_category(category, enabled_only=True)
    style_ids = [s.style_id for s in styles]
    if not style_ids:
        raise ValueError(f"品类 '{category.category_id}' 无可用视觉风格")

    scenes = list_scene_candidates(category, min_count=8, max_count=12)
    scene_ids = [s.scene_id for s in scenes]
    scene_labels = _scene_label_map(scenes)

    cta_presets = config_loader.load_cta_presets()
    cta_pairs: list[tuple[str, str]] = [
        (shape.shape_id, mat.material_id)
        for shape in cta_presets.shapes
        for mat in cta_presets.materials
    ]
    cta_pair_ids = [f"{sh}:{mt}" for sh, mt in cta_pairs]

    cooldown_window = category.cooldown_batches if recent_batches is None else recent_batches
    ledger = CooldownLedger(intent_repo)
    recent_intents = ledger.load_recent(
        category.category_id,
        language_code,
        recent_batches=cooldown_window,
        exclude_batch_id=exclude_batch_id,
    )
    style_pen, scene_pen, cta_pen, style_scene_pen = ledger.build_penalties(recent_intents)

    subject_schedule = _build_subject_schedule(set_count)
    # 按冷却惩罚升序排列初始偏好，避免连续批次重复开场
    ordered_styles = sorted(style_ids, key=lambda sid: (style_pen.get(sid, 0), sid))
    ordered_scenes = sorted(scene_ids, key=lambda sid: (scene_pen.get(sha256_hex(sid)[:12], 0), sid))
    ordered_cta_pairs = sorted(cta_pairs, key=lambda pair: (cta_pen.get(f"{pair[0]}:{pair[1]}", 0), pair))

    style_usage: Counter[str] = Counter()
    scene_usage: Counter[str] = Counter()
    cta_usage: Counter[str] = Counter()
    framing_usage: Counter[str] = Counter()
    angle_usage: Counter[str] = Counter()
    used_style_scene: set[tuple[str, str]] = set()
    used_style_cta: set[tuple[str, str]] = set()

    placed: list[DiversitySlot] = []

    for idx in range(set_count):
        set_number = idx + 1
        prev_style = placed[-1].art_style_id if placed else None
        subject = subject_schedule[idx]

        # 1. 选风格：严禁与上一套相同，优先均衡使用与冷却惩罚低
        style_candidates = [sid for sid in ordered_styles if sid != prev_style] or ordered_styles
        chosen_style = min(
            style_candidates,
            key=lambda sid: (
                style_usage[sid],
                style_pen.get(sid, 0),
                ordered_styles.index(sid),
            ),
        )

        # 2. 选场景：强制 (style, scene) 批次内唯一，避开冷却高频组合
        scene_candidates = [sc for sc in ordered_scenes if (chosen_style, sc) not in used_style_scene] or ordered_scenes
        chosen_scene = min(
            scene_candidates,
            key=lambda sc: (
                style_scene_pen.get((chosen_style, sha256_hex(sc)[:12]), 0),
                scene_usage[sc],
                scene_pen.get(sha256_hex(sc)[:12], 0),
                ordered_scenes.index(sc),
            ),
        )

        # 3. 选 CTA 形态×材质：强制 (style, cta_pair) 批次内唯一
        cta_candidates = [
            pair for pair in ordered_cta_pairs if (chosen_style, f"{pair[0]}:{pair[1]}") not in used_style_cta
        ] or ordered_cta_pairs
        chosen_shape, chosen_mat = min(
            cta_candidates,
            key=lambda pair: (
                cta_usage[f"{pair[0]}:{pair[1]}"],
                cta_pen.get(f"{pair[0]}:{pair[1]}", 0),
                ordered_cta_pairs.index(pair),
            ),
        )

        # 4. 联合优化 camera_framing 与 copy_angle，最大化与已放槽位的最小汉明距离 >= min_hamming
        best_choice: tuple[str, str] = (CAMERA_FRAMINGS[idx % len(CAMERA_FRAMINGS)], COPY_ANGLES[idx % len(COPY_ANGLES)])
        best_score: tuple[int, int, int, int] = (-1, -1, -999, -999)
        for framing in CAMERA_FRAMINGS:
            for angle in COPY_ANGLES:
                probe = DiversitySlot(
                    set_index=set_number,
                    art_style_id=chosen_style,
                    subject_mode=subject,
                    scene_id=chosen_scene,
                    scene_label=scene_labels[chosen_scene],
                    camera_framing=framing,
                    cta_shape_id=chosen_shape,
                    cta_material_id=chosen_mat,
                    copy_angle=angle,
                    pose_profile=_SUBJECT_TO_POSE[subject],
                    palette_key=palette_keys[idx % len(palette_keys)],
                )
                if placed:
                    dists = [hamming_distance_6(probe, existing) for existing in placed]
                    min_dist = min(dists)
                    meets = 1 if min_dist >= min_hamming else 0
                    sum_dist = sum(dists)
                else:
                    min_dist = 6
                    meets = 1
                    sum_dist = 6
                balance_penalty = -(framing_usage[framing] + angle_usage[angle])
                score = (meets, min_dist, balance_penalty, sum_dist)
                if score > best_score:
                    best_score = score
                    best_choice = (framing, angle)

        chosen_framing, chosen_angle = best_choice
        slot = DiversitySlot(
            set_index=set_number,
            art_style_id=chosen_style,
            subject_mode=subject,
            scene_id=chosen_scene,
            scene_label=scene_labels[chosen_scene],
            camera_framing=chosen_framing,
            cta_shape_id=chosen_shape,
            cta_material_id=chosen_mat,
            copy_angle=chosen_angle,
            pose_profile=_SUBJECT_TO_POSE[subject],
            palette_key=palette_keys[idx % len(palette_keys)],
        )
        placed.append(slot)
        style_usage[chosen_style] += 1
        scene_usage[chosen_scene] += 1
        cta_usage[slot.cta_shape_material] += 1
        framing_usage[chosen_framing] += 1
        angle_usage[chosen_angle] += 1
        used_style_scene.add((chosen_style, chosen_scene))
        used_style_cta.add((chosen_style, slot.cta_shape_material))

    pure_count = sum(1 for s in placed if s.subject_mode == "pure_object_hero")
    return DiversityPlan(
        category_id=category.category_id,
        language_code=language_code.upper(),
        set_count=set_count,
        pure_object_hero_ratio=round(pure_count / set_count, 4),
        cooldown_batches_checked=cooldown_window,
        cooldown_history_count=len(recent_intents),
        slots=tuple(placed),
        style_pool=tuple(style_ids),
        scene_pool=tuple(scene_ids),
        cta_pair_pool=tuple(cta_pair_ids),
    )
