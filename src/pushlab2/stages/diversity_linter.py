"""Stage 3C：整批 L1 多样性 Linter 与 D8 自动修复（<=3 轮，0 成本）（Layer 2）。

校验项目：
1. 相邻两套不得使用相同 ``art_style_id``；
2. 批次内 ``(art_style_id, scene_id)`` 100% 唯一；
3. 批次内 ``(art_style_id, cta_shape_material)`` 100% 唯一；
4. 任意两套 6 维汉明距离 ``>= 4``；
5. 任意两套主标题词元 Jaccard 相似度 ``<= 0.35``；
6. 批次内 CTA 文案零重复。
"""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pushlab2.core.contracts import AutoRepairRecord, Copy906Spec
from pushlab2.core.emoji_utils import extract_emojis
from pushlab2.stages.diversity_planner import (
    CAMERA_FRAMINGS,
    COPY_ANGLES,
    DiversitySlot,
    hamming_distance_6,
)

_NON_WORD_RE = re.compile(r"[^\w\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")
_HAS_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


class DiversityLintIssue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    rule_id: str
    set_indices: tuple[int, ...]
    severity: Literal["error", "warn"] = "error"
    message: str


class BatchDiversityReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    passed: bool
    set_count: int
    min_pairwise_hamming: int
    max_headline_jaccard: float
    duplicate_cta_count: int
    adjacent_style_collisions: int
    issues: tuple[DiversityLintIssue, ...] = ()
    repairs: tuple[AutoRepairRecord, ...] = ()
    rounds_used: int = Field(default=0, ge=0, le=3)


def tokenize_headline(text: str) -> set[str]:
    """将标题切分为稳定词元集合（拉丁语种按词，CJK 使用字/双字切分并移除 Emoji 噪音）。"""
    cleaned = text
    for emo in extract_emojis(text):
        cleaned = cleaned.replace(emo, " ")
    cleaned = cleaned.lower().strip()
    if not cleaned:
        return set()
    if _HAS_CJK_RE.search(cleaned):
        compact = _NON_WORD_RE.sub("", cleaned)
        if len(compact) <= 2:
            return {compact} if compact else set()
        return {compact[i : i + 2] for i in range(len(compact) - 1)}
    return {tok for tok in _NON_WORD_RE.split(cleaned) if len(tok) >= 2}


def headline_jaccard(a: str, b: str) -> float:
    ta = tokenize_headline(a)
    tb = tokenize_headline(b)
    if not ta and not tb:
        return 0.0
    union = ta | tb
    if not union:
        return 0.0
    return len(ta & tb) / len(union)


def lint_batch_diversity(
    slots: Sequence[DiversitySlot],
    copies_906: Sequence[Copy906Spec] = (),
    *,
    min_hamming: int = 4,
    max_headline_jaccard: float = 0.35,
) -> BatchDiversityReport:
    """对整批槽位与 906 文案执行 L1 多样性检查。"""
    n = len(slots)
    issues: list[DiversityLintIssue] = []
    adjacent_collisions = 0
    seen_style_scene: dict[tuple[str, str], int] = {}
    seen_style_cta: dict[tuple[str, str], int] = {}

    for idx, slot in enumerate(slots):
        if idx > 0 and slots[idx - 1].art_style_id == slot.art_style_id:
            adjacent_collisions += 1
            issues.append(
                DiversityLintIssue(
                    rule_id="adjacent_style_collision",
                    set_indices=(slots[idx - 1].set_index, slot.set_index),
                    message=f"相邻套系共用相同视觉风格: {slot.art_style_id}",
                )
            )
        ss = (slot.art_style_id, slot.scene_id)
        if ss in seen_style_scene:
            issues.append(
                DiversityLintIssue(
                    rule_id="duplicate_style_scene",
                    set_indices=(seen_style_scene[ss], slot.set_index),
                    message=f"重复 (art_style_id, scene_id) 组合: {ss}",
                )
            )
        else:
            seen_style_scene[ss] = slot.set_index

        sc = (slot.art_style_id, slot.cta_shape_material)
        if sc in seen_style_cta:
            issues.append(
                DiversityLintIssue(
                    rule_id="duplicate_style_cta_pair",
                    set_indices=(seen_style_cta[sc], slot.set_index),
                    message=f"重复 (art_style_id, cta_shape_material) 组合: {sc}",
                )
            )
        else:
            seen_style_cta[sc] = slot.set_index

    min_pair_h = 6 if n <= 1 else 6
    if n >= 2:
        min_pair_h = min(
            hamming_distance_6(slots[i], slots[j])
            for i in range(n)
            for j in range(i + 1, n)
        )
        for i in range(n):
            for j in range(i + 1, n):
                dist = hamming_distance_6(slots[i], slots[j])
                if dist < min_hamming:
                    issues.append(
                        DiversityLintIssue(
                            rule_id="hamming_distance_too_low",
                            set_indices=(slots[i].set_index, slots[j].set_index),
                            message=f"6 维汉明距离为 {dist}，低于阈值 {min_hamming}",
                        )
                    )

    max_jac = 0.0
    dup_cta_count = 0
    if copies_906:
        m = len(copies_906)
        seen_ctas: dict[str, int] = {}
        for idx, cp in enumerate(copies_906):
            norm_cta = cp.cta_label.strip().lower()
            set_no = slots[idx].set_index if idx < n else idx + 1
            if norm_cta in seen_ctas:
                dup_cta_count += 1
                issues.append(
                    DiversityLintIssue(
                        rule_id="duplicate_cta_label",
                        set_indices=(seen_ctas[norm_cta], set_no),
                        message=f"批次内出现重复 CTA 文案: {cp.cta_label}",
                    )
                )
            else:
                seen_ctas[norm_cta] = set_no

        for i in range(m):
            for j in range(i + 1, m):
                jac = headline_jaccard(copies_906[i].headline, copies_906[j].headline)
                if jac > max_jac:
                    max_jac = jac
                if jac > max_headline_jaccard:
                    si = slots[i].set_index if i < n else i + 1
                    sj = slots[j].set_index if j < n else j + 1
                    issues.append(
                        DiversityLintIssue(
                            rule_id="headline_jaccard_too_high",
                            set_indices=(si, sj),
                            message=f"主标题词元 Jaccard={jac:.3f}，超过阈值 {max_headline_jaccard}",
                        )
                    )

    return BatchDiversityReport(
        passed=not any(issue.severity == "error" for issue in issues),
        set_count=n,
        min_pairwise_hamming=min_pair_h,
        max_headline_jaccard=round(max_jac, 4),
        duplicate_cta_count=dup_cta_count,
        adjacent_style_collisions=adjacent_collisions,
        issues=tuple(issues),
    )


def auto_repair_batch_diversity(
    slots: Sequence[DiversitySlot],
    copies_906: Sequence[Copy906Spec],
    *,
    style_pool: Sequence[str],
    scene_pool: Sequence[str],
    cta_pair_pool: Sequence[str],
    scene_labels: dict[str, str] | None = None,
    fallback_ctas: Sequence[str] = (),
    fallback_openers: Sequence[str] = (),
    fallback_headlines: Sequence[str] = (),
    min_hamming: int = 4,
    max_headline_jaccard: float = 0.35,
) -> tuple[list[DiversitySlot], list[Copy906Spec], BatchDiversityReport]:
    """D8 确定性多样性自动修复（最多 3 轮，自动替换碰撞槽位并记录 ``AutoRepairRecord``）。"""
    cur_slots = list(slots)
    cur_copies = list(copies_906)
    records: list[AutoRepairRecord] = []
    rounds_used = 0
    labels = scene_labels or {}

    def _find_target_idx(issue: DiversityLintIssue) -> int:
        target_set_no = issue.set_indices[-1]
        for idx, sl in enumerate(cur_slots):
            if sl.set_index == target_set_no:
                return idx
        return min(max(0, target_set_no - 1), len(cur_slots) - 1)

    for round_index in range(1, 4):
        report = lint_batch_diversity(
            cur_slots,
            cur_copies,
            min_hamming=min_hamming,
            max_headline_jaccard=max_headline_jaccard,
        )
        if report.passed:
            break
        rounds_used = round_index
        changed_this_round = False

        for issue in report.issues:
            if not cur_slots:
                break
            idx = _find_target_idx(issue)
            slot = cur_slots[idx]

            if issue.rule_id == "adjacent_style_collision":
                prev_st = cur_slots[idx - 1].art_style_id if idx > 0 else ""
                next_st = cur_slots[idx + 1].art_style_id if idx + 1 < len(cur_slots) else ""
                alt = next((st for st in style_pool if st not in {prev_st, next_st}), None)
                if alt and alt != slot.art_style_id:
                    cur_slots[idx] = slot.model_copy(update={"art_style_id": alt})
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=f"set_{slot.set_index}",
                            rule_id="adjacent_style_collision",
                            before_excerpt=slot.art_style_id,
                            after_excerpt=alt,
                            reason="自动替换相邻重复的视觉风格",
                        )
                    )
                    changed_this_round = True

            elif issue.rule_id == "duplicate_style_scene":
                used_ss = {(s.art_style_id, s.scene_id) for i, s in enumerate(cur_slots) if i != idx}
                alt_scene = next((sc for sc in scene_pool if (slot.art_style_id, sc) not in used_ss), None)
                if alt_scene and alt_scene != slot.scene_id:
                    cur_slots[idx] = slot.model_copy(
                        update={
                            "scene_id": alt_scene,
                            "scene_label": labels.get(alt_scene, alt_scene),
                        }
                    )
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=f"set_{slot.set_index}",
                            rule_id="duplicate_style_scene",
                            before_excerpt=f"{slot.art_style_id}:{slot.scene_id}",
                            after_excerpt=f"{slot.art_style_id}:{alt_scene}",
                            reason="自动替换为未占用的 (style, scene) 组合",
                        )
                    )
                    changed_this_round = True

            elif issue.rule_id == "duplicate_style_cta_pair":
                used_sc = {(s.art_style_id, s.cta_shape_material) for i, s in enumerate(cur_slots) if i != idx}
                alt_pair = next((p for p in cta_pair_pool if (slot.art_style_id, p) not in used_sc), None)
                if alt_pair and ":" in alt_pair:
                    sh, mt = alt_pair.split(":", 1)
                    cur_slots[idx] = slot.model_copy(update={"cta_shape_id": sh, "cta_material_id": mt})
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=f"set_{slot.set_index}",
                            rule_id="duplicate_style_cta_pair",
                            before_excerpt=slot.cta_shape_material,
                            after_excerpt=alt_pair,
                            reason="自动替换为未占用的 (style, cta_shape_material) 组合",
                        )
                    )
                    changed_this_round = True

            elif issue.rule_id == "hamming_distance_too_low":
                # 优先尝试调整 camera_framing、copy_angle 与 cta_pair 拉开 6 维汉明距离
                best_slot = slot
                best_min_dist = min(
                    (hamming_distance_6(slot, other) for i, other in enumerate(cur_slots) if i != idx),
                    default=6,
                )
                used_sc = {(s.art_style_id, s.cta_shape_material) for i, s in enumerate(cur_slots) if i != idx}
                for fr in CAMERA_FRAMINGS:
                    for ang in COPY_ANGLES:
                        for pair in cta_pair_pool:
                            if ":" not in pair or (slot.art_style_id, pair) in used_sc:
                                continue
                            sh, mt = pair.split(":", 1)
                            cand = slot.model_copy(
                                update={
                                    "camera_framing": fr,
                                    "copy_angle": ang,
                                    "cta_shape_id": sh,
                                    "cta_material_id": mt,
                                }
                            )
                            min_d = min(
                                (hamming_distance_6(cand, other) for i, other in enumerate(cur_slots) if i != idx),
                                default=6,
                            )
                            if min_d > best_min_dist:
                                best_min_dist = min_d
                                best_slot = cand
                                if best_min_dist >= min_hamming:
                                    break
                        if best_min_dist >= min_hamming:
                            break
                    if best_min_dist >= min_hamming:
                        break
                if best_slot != slot:
                    cur_slots[idx] = best_slot
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=f"set_{slot.set_index}",
                            rule_id="hamming_distance_too_low",
                            before_excerpt="|".join(slot.as_6tuple()),
                            after_excerpt="|".join(best_slot.as_6tuple()),
                            reason=f"自动正交重排槽位以提升 6 维汉明距离至 {best_min_dist}",
                        )
                    )
                    changed_this_round = True

            elif issue.rule_id == "duplicate_cta_label" and idx < len(cur_copies):
                used_ctas = {c.cta_label.strip().lower() for i, c in enumerate(cur_copies) if i != idx}
                old_cta = cur_copies[idx].cta_label
                alt_cta = next((c for c in fallback_ctas if c.strip().lower() not in used_ctas), None)
                if alt_cta is None:
                    alt_cta = f"{old_cta} {slot.set_index}".strip()
                if alt_cta != old_cta:
                    cur_copies[idx] = cur_copies[idx].model_copy(update={"cta_label": alt_cta})
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=f"set_{slot.set_index}.cta",
                            rule_id="duplicate_cta_label",
                            before_excerpt=old_cta,
                            after_excerpt=alt_cta,
                            reason="自动替换批次内重复 CTA 文案",
                        )
                    )
                    changed_this_round = True

            elif issue.rule_id == "headline_jaccard_too_high" and idx < len(cur_copies):
                old_hl = cur_copies[idx].headline
                existing_low = {c.headline.strip().lower() for i, c in enumerate(cur_copies) if i != idx}
                cur_worst = max(
                    (headline_jaccard(old_hl, c.headline) for i, c in enumerate(cur_copies) if i != idx),
                    default=0.0,
                )
                candidates: list[str] = []
                # 1) 优先从品类/语言池自然候选主标题中选择（严禁拼接 v07 / #N / snake_case）
                for fb in fallback_headlines:
                    cleaned_fb = fb.strip()
                    if cleaned_fb and cleaned_fb.lower() not in existing_low:
                        candidates.append(cleaned_fb)
                # 2) 若候选池耗尽，才组合自然开头 + 干净场景/风格短语（无版本号后缀）
                opener_list = [o.strip() for o in fallback_openers if o.strip()]
                if _HAS_CJK_RE.search(old_hl):
                    opener = opener_list[idx % len(opener_list)] if opener_list else "注目"
                    natural_tails = ("新スタイル公開", "今すぐチェック", "今日の厳選", "おすすめ特集", "フレッシュ更新")
                    for tail in natural_tails:
                        cand = f"{opener}・{tail}"
                        if cand.lower() not in existing_low:
                            candidates.append(cand)
                else:
                    cta_verb = cur_copies[idx].cta_label.strip()
                    natural_phrases = (
                        "Crisp New Style",
                        "Fresh Daily Pick",
                        "Bold Visual Energy",
                        "Clean Modern Mood",
                        "Instant Vibe Shift",
                        "Curated Look Live",
                        "Bright Focal Contrast",
                        "Handpicked Glow",
                    )
                    for p in natural_phrases:
                        if p.lower() not in existing_low:
                            candidates.append(p)
                    for op in opener_list:
                        cand = f"{op} {cta_verb}".strip()
                        if cand and cand.lower() not in existing_low:
                            candidates.append(cand)

                new_hl = old_hl
                best_jac = cur_worst
                for cand in candidates:
                    worst = max(
                        (headline_jaccard(cand, c.headline) for i, c in enumerate(cur_copies) if i != idx),
                        default=0.0,
                    )
                    if worst < best_jac:
                        best_jac = worst
                        new_hl = cand
                    if worst <= max_headline_jaccard:
                        break
                if new_hl != old_hl:
                    cur_copies[idx] = cur_copies[idx].model_copy(update={"headline": new_hl})
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=f"set_{slot.set_index}.headline",
                            rule_id="headline_jaccard_too_high",
                            before_excerpt=old_hl,
                            after_excerpt=new_hl,
                            reason=f"自动分化高相似度主标题词元 (max_jaccard->{best_jac:.3f})",
                        )
                    )
                    changed_this_round = True

        if not changed_this_round:
            break

    final_report = lint_batch_diversity(
        cur_slots,
        cur_copies,
        min_hamming=min_hamming,
        max_headline_jaccard=max_headline_jaccard,
    )
    return cur_slots, cur_copies, final_report.model_copy(
        update={"repairs": tuple(records), "rounds_used": rounds_used}
    )
