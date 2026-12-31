"""Stage 2：参考池校验、四要素绑定与 ``master_reference_paths`` 冻结快照（Layer 2）。

关键保证：
- 主参考应用 + 最多 5 个辅助参考应用，且必须严格满足同 ``category_id`` 与同 ``monetization_mode``；
- 编译前强制绑定全部 4 要素（``background`` / ``hero`` / ``cta`` / ``copy``）；
- 编译前冻结 ``master_reference_paths`` 并写入 ``ReferenceAppEvidence.metadata``，纳入 ``snapshot_hash``；
- 缺失有效截图或任意要素时立即抛出 ``ValidationBlockedError``。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from pushlab2.core.contracts import (
    CategorySpec,
    FourElementEvidence,
    ReferenceAppEvidence,
    ReferencePoolSnapshot,
    RegionSpec,
    compute_fingerprint,
)
from pushlab2.core.errors import ValidationBlockedError
from pushlab2.stages.category import MonetizationMode, assert_same_monetization, get_monetization_mode
from pushlab2.storage.repos import ReferenceAppRepo, ReferencePoolRepo, ReferenceSnapshotRepo

MAX_AUXILIARY_APPS = 5
REQUIRED_ELEMENTS: tuple[str, ...] = ("background", "hero", "cta", "copy")


class FrozenReferencePool(BaseModel):
    """Stage 2 输出的不可变参考池封装（保留冻结主参考图路径与四要素映射）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot: ReferencePoolSnapshot
    monetization_mode: MonetizationMode
    primary_app_id: str
    auxiliary_app_ids: tuple[str, ...] = ()
    master_reference_paths: tuple[str, ...] = ()
    screenshot_paths: tuple[str, ...] = ()
    element_bindings: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @property
    def snapshot_id(self) -> str:
        return self.snapshot.snapshot_id

    @property
    def snapshot_fingerprint(self) -> str:
        return self.snapshot.snapshot_hash


def _extract_app_paths(app: ReferenceAppEvidence, *keys: str) -> list[str]:
    found: list[str] = []
    for key in keys:
        val = app.metadata.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
        elif isinstance(val, (list, tuple)):
            for item in val:
                if isinstance(item, str) and item.strip():
                    found.append(item.strip())
    return found


def _dedupe_preserve_order(items: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return tuple(out)


def _derive_element_bindings(
    apps: Sequence[ReferenceAppEvidence],
) -> dict[str, dict[str, Any]]:
    """从主/辅参考应用提取并核验 ``background / hero / cta / copy`` 四要素绑定。"""
    bindings: dict[str, dict[str, Any]] = {}
    evidence_fallback_map = {
        "background": "visual_motif",
        "hero": "proof_point",
        "cta": "action_cue",
        "copy": "hook",
    }

    for element in REQUIRED_ELEMENTS:
        # 优先读取显式 metadata["element_bindings"][element]
        explicit_hit: dict[str, Any] | None = None
        for app in apps:
            raw_map = app.metadata.get("element_bindings")
            if isinstance(raw_map, dict):
                entry = raw_map.get(element)
                if isinstance(entry, str) and entry.strip():
                    explicit_hit = {"app_id": app.app_id, "value": entry.strip(), "source": "explicit_binding"}
                    break
                if isinstance(entry, dict) and str(entry.get("value") or entry.get("description") or "").strip():
                    explicit_hit = {
                        "app_id": app.app_id,
                        "value": str(entry.get("value") or entry.get("description")).strip(),
                        "source": "explicit_binding",
                    }
                    break
        if explicit_hit is not None:
            bindings[element] = explicit_hit
            continue

        # 其次回退到标准 FourElementEvidence 字段
        ev_field = evidence_fallback_map[element]
        for app in apps:
            val = getattr(app.evidence, ev_field, "").strip()
            if val:
                bindings[element] = {"app_id": app.app_id, "value": val, "source": f"evidence.{ev_field}"}
                break

    missing = [el for el in REQUIRED_ELEMENTS if el not in bindings]
    if missing:
        raise ValidationBlockedError(
            f"参考池四要素绑定不完整，缺失: {', '.join(missing)}",
            details={"missing_elements": missing},
        )
    return bindings


def _enrich_app_metadata(
    app: ReferenceAppEvidence,
    *,
    category: CategorySpec,
    mode: MonetizationMode,
    role: str,
    master_paths: tuple[str, ...],
    app_screenshots: tuple[str, ...],
    element_bindings: dict[str, dict[str, Any]],
) -> ReferenceAppEvidence:
    merged_meta = dict(app.metadata)
    merged_meta["category_id"] = category.category_id
    merged_meta["monetization_mode"] = mode
    merged_meta["pool_role"] = role
    merged_meta["screenshot_paths"] = list(app_screenshots)
    merged_meta["master_reference_paths"] = list(master_paths)
    if role == "primary":
        merged_meta["element_bindings"] = element_bindings

    # 补全标准 FourElementEvidence 字段，避免下游读取时留空
    ev = FourElementEvidence(
        hook=app.evidence.hook or str(element_bindings["copy"]["value"]),
        visual_motif=app.evidence.visual_motif or str(element_bindings["background"]["value"]),
        proof_point=app.evidence.proof_point or str(element_bindings["hero"]["value"]),
        action_cue=app.evidence.action_cue or str(element_bindings["cta"]["value"]),
    )
    return app.model_copy(update={"metadata": merged_meta, "evidence": ev})


def verify_snapshot_integrity(snapshot: ReferencePoolSnapshot) -> bool:
    """校验快照的 ``snapshot_hash`` 与内容完全一致。"""
    if not snapshot.snapshot_hash:
        return False
    expected = compute_fingerprint(snapshot, exclude_fields=frozenset({"snapshot_hash"}))
    return snapshot.snapshot_hash == expected


def extract_master_reference_paths(snapshot: ReferencePoolSnapshot) -> tuple[str, ...]:
    """从冻结快照中读取 ``master_reference_paths``（优先顶层字段，保序去重）。"""
    if snapshot.master_reference_paths:
        return _dedupe_preserve_order(snapshot.master_reference_paths)
    collected: list[str] = []
    for app in snapshot.apps:
        collected.extend(_extract_app_paths(app, "master_reference_paths"))
    if not collected:
        for app in snapshot.apps:
            collected.extend(_extract_app_paths(app, "screenshot_paths", "screenshots"))
    return _dedupe_preserve_order(collected)


def build_reference_pool_snapshot(
    pool_id: str,
    category: CategorySpec,
    region: RegionSpec,
    *,
    primary_app: ReferenceAppEvidence,
    auxiliary_apps: Sequence[ReferenceAppEvidence] = (),
    snapshot_id: str | None = None,
    validate_files_exist: bool = False,
    pool_repo: ReferencePoolRepo | None = None,
    app_repo: ReferenceAppRepo | None = None,
    snapshot_repo: ReferenceSnapshotRepo | None = None,
) -> FrozenReferencePool:
    """校验并冻结 Stage 2 参考池快照（主参考 + 最多 5 个辅助参考）。"""
    if len(auxiliary_apps) > MAX_AUXILIARY_APPS:
        raise ValidationBlockedError(
            f"参考池辅助应用数量超限: 最多 {MAX_AUXILIARY_APPS} 个，当前 {len(auxiliary_apps)} 个"
        )

    expected_mode = get_monetization_mode(category)
    all_raw = [primary_app, *auxiliary_apps]
    seen_app_ids: set[str] = set()

    for idx, app in enumerate(all_raw):
        role = "primary" if idx == 0 else f"auxiliary[{idx}]"
        if app.app_id in seen_app_ids:
            raise ValidationBlockedError(f"参考池存在重复 app_id: {app.app_id}")
        seen_app_ids.add(app.app_id)

        declared_cat = app.metadata.get("category_id")
        if declared_cat is not None and str(declared_cat).strip() != category.category_id:
            raise ValidationBlockedError(
                f"品类隔离拦截：{role} ({app.app_id}) 属于 '{declared_cat}'，"
                f"与目标品类 '{category.category_id}' 不一致"
            )
        declared_mode = app.metadata.get("monetization_mode")
        assert_same_monetization(
            category,
            str(declared_mode) if declared_mode is not None else None,
            context_label=f"{role} ({app.app_id})",
        )

    # 收集所有有效截图与主参考图路径
    all_screenshots_raw: list[str] = []
    app_shots_map: dict[str, tuple[str, ...]] = {}
    explicit_masters_raw: list[str] = []
    fallback_masters_raw: list[str] = []
    for app in all_raw:
        shots = _dedupe_preserve_order(_extract_app_paths(app, "screenshot_paths", "screenshots"))
        masters = _dedupe_preserve_order(_extract_app_paths(app, "master_reference_paths"))
        if validate_files_exist:
            valid_shots = tuple(p for p in shots if Path(p).exists() and Path(p).is_file())
            valid_masters = tuple(p for p in masters if Path(p).exists() and Path(p).is_file())
        else:
            valid_shots = shots
            valid_masters = masters
        combined_app = _dedupe_preserve_order([*valid_masters, *valid_shots])
        app_shots_map[app.app_id] = combined_app
        all_screenshots_raw.extend(combined_app)
        if valid_masters:
            explicit_masters_raw.extend(valid_masters)
        elif valid_shots:
            fallback_masters_raw.extend(valid_shots[:2])

    all_screenshots = _dedupe_preserve_order(all_screenshots_raw)
    if not all_screenshots:
        raise ValidationBlockedError(
            f"参考池 '{pool_id}' 缺少有效截图，拒绝冻结快照",
            details={"pool_id": pool_id, "category_id": category.category_id},
        )

    master_reference_paths = (
        _dedupe_preserve_order(explicit_masters_raw)
        if explicit_masters_raw
        else (_dedupe_preserve_order(fallback_masters_raw) or all_screenshots[:1])
    )
    element_bindings = _derive_element_bindings(all_raw)

    frozen_apps = tuple(
        _enrich_app_metadata(
            app,
            category=category,
            mode=expected_mode,
            role="primary" if idx == 0 else "auxiliary",
            master_paths=master_reference_paths,
            app_screenshots=app_shots_map[app.app_id],
            element_bindings=element_bindings,
        )
        for idx, app in enumerate(all_raw)
    )

    resolved_snapshot_id = snapshot_id or f"snap_{pool_id}_{category.category_id}_{region.region_code.lower()}"
    snapshot = ReferencePoolSnapshot(
        snapshot_id=resolved_snapshot_id,
        pool_id=pool_id,
        category_id=category.category_id,
        region_code=region.region_code.upper(),
        language_code=region.language_code.upper(),
        monetization_mode=expected_mode,
        master_reference_paths=master_reference_paths,
        apps=frozen_apps,
    ).with_hash()

    if pool_repo is not None:
        pool_repo.upsert(
            pool_id=pool_id,
            category_id=category.category_id,
            region_code=region.region_code.upper(),
            language_code=region.language_code.upper(),
            display_name=f"{category.display_name} ({expected_mode})",
            source_kind="stage2_frozen",
            metadata={
                "monetization_mode": expected_mode,
                "primary_app_id": primary_app.app_id,
                "auxiliary_app_ids": [a.app_id for a in auxiliary_apps],
                "master_reference_paths": list(master_reference_paths),
            },
        )
    if app_repo is not None:
        for app in frozen_apps:
            app_repo.upsert(pool_id, app)
    if snapshot_repo is not None:
        snapshot = snapshot_repo.save(snapshot)

    return FrozenReferencePool(
        snapshot=snapshot,
        monetization_mode=expected_mode,
        primary_app_id=primary_app.app_id,
        auxiliary_app_ids=tuple(a.app_id for a in auxiliary_apps),
        master_reference_paths=master_reference_paths,
        screenshot_paths=all_screenshots,
        element_bindings=element_bindings,
    )
