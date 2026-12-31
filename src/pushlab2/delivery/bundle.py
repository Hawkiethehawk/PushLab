"""Stage 5 交付包写入器（Layer 4）。

职责：
- 分配永不覆盖的版本化唯一输出目录；
- 扁平命名导出 ``<Prefix>-<LANG>-<idx>-<01..04>.png``（顺序严格固定：``01=160, 02=265, 03=625, 04=500``）；
- 可选执行默认关闭的 ``ButtonOverlayPostProcessor``；
- 执行物理完整性硬校验、非阻塞像素观察与批次主图 pHash/直方图相似簇检测；
- 写出 ``preview.html``、``文案库.xlsx``、严格符合契约的 ``export_manifest.json`` 与 ``delivery_bundle.json``，
  为下游内容库与外部投放平台消费做好准备（本模块零外部写入）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil

from pushlab2.core.contracts import (
    AutoRepairRecord,
    CreativeIntent,
    CtaPresetsConfig,
    DeliveryBundle,
    ExportManifest,
    FinalizedSetResult,
    PixelObservation,
    compute_fingerprint,
    utc_now_iso,
)
from pushlab2.delivery.excel_exporter import CopyExcelEntry, export_copy_excel
from pushlab2.delivery.overlay_cta import ButtonOverlayPostProcessor
from pushlab2.delivery.pixel_qc import (
    build_finalized_set_result,
    detect_batch_similarity_clusters,
    inspect_delivered_set,
)
from pushlab2.delivery.preview_html import PreviewSetEntry, write_preview_html

# 严禁更改的扁平输出顺序：01=160, 02=265, 03=625, 04=500
CANONICAL_SPEC_ORDER: tuple[tuple[str, str], ...] = (
    ("exact_160", "01"),
    ("exact_265", "02"),
    ("exact_625", "03"),
    ("exact_500", "04"),
)

_SAFE_TOKEN_RE = re.compile(r"[^A-Za-z0-9_]+")


@dataclass(frozen=True)
class BundleItemInput:
    """写入交付包时的单套物料输入描述。"""

    intent: CreativeIntent
    provider_id: str
    spec_paths: Mapping[str, str | Path]
    raw_paths: Mapping[str, str | Path] = field(default_factory=dict)
    repairs: Sequence[AutoRepairRecord] = ()


def _sanitize_token(raw: str, *, fallback: str = "SET") -> str:
    cleaned = _SAFE_TOKEN_RE.sub("_", raw.strip()).strip("_")
    return cleaned or fallback


def allocate_unique_bundle_dir(output_root: str | Path, folder_name: str) -> Path:
    """原子分配永不覆盖的唯一输出目录（重名自动追加 ``_v2``, ``_v3``, ...）。"""
    root = Path(output_root)
    root.mkdir(parents=True, exist_ok=True)
    base_name = _sanitize_token(folder_name, fallback="bundle")

    candidate = root / base_name
    version = 1
    while True:
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            version += 1
            candidate = root / f"{base_name}_v{version}"


def format_flat_filename(
    prefix: str,
    language_code: str,
    set_index: int,
    spec_key: str,
    *,
    provider_tag: str = "",
) -> str:
    """生成规范扁平文件名 ``<Prefix>-<LANG>-<idx>-<01..04>.png``。"""
    order_map = dict(CANONICAL_SPEC_ORDER)
    if spec_key not in order_map:
        raise ValueError(f"未知规范规格 key: {spec_key}")
    safe_prefix = _sanitize_token(prefix, fallback="Push")
    if provider_tag:
        safe_prefix = f"{safe_prefix}_{_sanitize_token(provider_tag, fallback='eng')}"
    safe_lang = _sanitize_token(language_code, fallback="EN").upper()
    slot_code = order_map[spec_key]
    return f"{safe_prefix}-{safe_lang}-{int(set_index):02d}-{slot_code}.png"


def _summarize_observations(observations: Sequence[PixelObservation]) -> str:
    non_blocking_issues = [o for o in observations if not o.blocking and not o.passed]
    blocking_issues = [o for o in observations if o.blocking and not o.passed]
    parts: list[str] = []
    if blocking_issues:
        parts.append(f"阻断:{len(blocking_issues)}")
    if non_blocking_issues:
        checks = sorted({o.check_id for o in non_blocking_issues})
        parts.append(f"提示:{len(non_blocking_issues)}({','.join(checks)})")
    return "; ".join(parts) if parts else "正常"


def write_delivery_bundle(
    items: Sequence[BundleItemInput],
    *,
    output_root: str | Path,
    batch_id: str,
    prefix: str = "",
    category_id: str = "",
    language_code: str = "",
    provider_id: str = "",
    folder_name: str | None = None,
    overlay_processor: ButtonOverlayPostProcessor | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    expected_sizes: Mapping[str, tuple[int, int]] | None = None,
    soft_max_bytes: int = 1_500_000,
    soft_min_bytes: int = 10_000,
    max_phash_distance: int = 6,
    min_hist_similarity: float = 0.94,
    embed_preview_images: bool = False,
    excel_filename: str = "文案库.xlsx",
    preview_filename: str = "preview.html",
    manifest_filename: str = "export_manifest.json",
    bundle_filename: str = "delivery_bundle.json",
) -> DeliveryBundle:
    """写出完整本地交付包（零外部写入），返回严格符合契约的 ``DeliveryBundle``。"""
    if not items:
        raise ValueError("write_delivery_bundle 至少需要 1 套物料输入")

    first_intent = items[0].intent
    eff_category = category_id or first_intent.category_id
    eff_language = language_code or first_intent.language_code
    eff_prefix = prefix or eff_category
    distinct_providers = sorted({item.provider_id for item in items})
    eff_provider = provider_id or (distinct_providers[0] if len(distinct_providers) == 1 else "multi")

    # 仅在同 (language_code, set_index) 存在多引擎对比时追加引擎后缀防止文件名碰撞
    slot_key_counts = Counter((it.intent.language_code.upper(), it.intent.set_index) for it in items)
    needs_provider_tag = any(cnt > 1 for cnt in slot_key_counts.values())

    base_folder = folder_name or f"{eff_prefix}_{eff_language.upper()}_{batch_id}"
    export_dir = allocate_unique_bundle_dir(output_root, base_folder)

    raw_dir = export_dir / "raw"
    copied_records: list[tuple[BundleItemInput, dict[str, Path], dict[str, Path], dict[str, str]]] = []
    present_specs: set[str] = set()

    for item in items:
        intent = item.intent
        tag = item.provider_id if needs_provider_tag else ""
        delivered_map: dict[str, Path] = {}
        raw_map: dict[str, Path] = {}
        filename_map: dict[str, str] = {}

        for spec_key, _slot_code in CANONICAL_SPEC_ORDER:
            flat_name = format_flat_filename(
                eff_prefix,
                intent.language_code,
                intent.set_index,
                spec_key,
                provider_tag=tag,
            )
            dest_path = export_dir / flat_name
            src_raw_override = item.raw_paths.get(spec_key)
            src_spec = item.spec_paths.get(spec_key)

            if src_spec is None:
                continue

            src_path = Path(src_spec)
            if not src_path.exists() or not src_path.is_file():
                # 保留路径映射以便物理校验准确产出 blocking=True 缺失观察
                delivered_map[spec_key] = dest_path
                filename_map[spec_key] = flat_name
                continue

            # 若启用叠层或显式传入 raw_paths，则保存原始图副本至 raw/ 供 HTML 对照切换
            will_overlay = overlay_processor is not None and overlay_processor.should_apply(
                item.provider_id, spec_key
            )
            if will_overlay or src_raw_override is not None:
                raw_dir.mkdir(parents=True, exist_ok=True)
                raw_src = Path(src_raw_override) if src_raw_override is not None else src_path
                if raw_src.exists() and raw_src.is_file():
                    raw_dest = raw_dir / flat_name
                    shutil.copy2(raw_src, raw_dest)
                    raw_map[spec_key] = raw_dest

            if overlay_processor is not None and will_overlay:
                overlay_processor.process_file(
                    src_path,
                    dest_path,
                    provider_id=item.provider_id,
                    spec_key=spec_key,
                    cta_label=intent.copy_906.cta_label,
                    bg_hex=intent.cta_bg_hex,
                    text_hex=intent.cta_text_hex,
                    shape_id=intent.cta_shape_id,
                    material_id=intent.cta_material_id,
                )
            else:
                shutil.copy2(src_path, dest_path)

            delivered_map[spec_key] = dest_path
            filename_map[spec_key] = flat_name
            present_specs.add(spec_key)

        copied_records.append((item, delivered_map, raw_map, filename_map))

    # 1. 逐套执行物理完整性与非阻塞像素检查
    inspections = []
    master_625_map: dict[str, Path] = {}
    for item, delivered_map, _raw_map, _filename_map in copied_records:
        inspection = inspect_delivered_set(
            delivered_map,
            expected_sizes=expected_sizes,
            cta_presets=cta_presets,
            soft_max_bytes=soft_max_bytes,
            soft_min_bytes=soft_min_bytes,
        )
        inspections.append(inspection)
        m625 = delivered_map.get("exact_625")
        if m625 is not None and m625.exists() and m625.is_file():
            key_id = (
                f"{item.intent.intent_id}@{item.provider_id}"
                if needs_provider_tag
                else item.intent.intent_id
            )
            master_625_map[key_id] = m625

    # 2. 跨批次 625 主图执行 pHash/直方图聚类（非阻塞）
    clusters, cluster_obs = detect_batch_similarity_clusters(
        master_625_map,
        max_phash_distance=max_phash_distance,
        min_hist_similarity=min_hist_similarity,
        spec_key="exact_625",
    )

    cluster_obs_by_member: dict[str, list[PixelObservation]] = {}
    for cl, obs in zip(clusters, cluster_obs, strict=True):
        for member_id in cl.member_ids:
            cluster_obs_by_member.setdefault(member_id, []).append(obs)

    # 3. 组装 FinalizedSetResult、Excel 与 Preview 条目
    finalized_sets: list[FinalizedSetResult] = []
    excel_entries: list[CopyExcelEntry] = []
    preview_entries: list[PreviewSetEntry] = []

    for (item, delivered_map, raw_map, filename_map), inspection in zip(
        copied_records, inspections, strict=True
    ):
        intent = item.intent
        member_key = (
            f"{intent.intent_id}@{item.provider_id}"
            if needs_provider_tag
            else intent.intent_id
        )
        extra_obs = cluster_obs_by_member.get(member_key, [])
        fin_set = build_finalized_set_result(
            intent_id=intent.intent_id,
            batch_id=batch_id,
            provider_id=item.provider_id,
            inspection=inspection,
            extra_observations=extra_obs,
        )
        finalized_sets.append(fin_set)

        excel_entries.append(
            CopyExcelEntry(
                intent=intent,
                provider_id=item.provider_id,
                spec_files=filename_map,
                physical_ok=fin_set.all_blocking_ok,
                observation_summary=_summarize_observations(fin_set.observations),
            )
        )
        preview_entries.append(
            PreviewSetEntry(
                intent_id=intent.intent_id,
                batch_id=batch_id,
                set_index=intent.set_index,
                provider_id=item.provider_id,
                category_id=intent.category_id,
                language_code=intent.language_code,
                style_id=intent.style_id,
                pillar_label=intent.pillar_trace.label,
                headline=intent.copy_906.headline,
                subheadline=intent.copy_906.subheadline,
                cta_label=intent.copy_906.cta_label,
                copy_pushes=intent.copy_pushes,
                delivered_paths=delivered_map,
                raw_paths=raw_map,
                observations=fin_set.observations,
                repairs=item.repairs,
                physical_ok=fin_set.all_blocking_ok,
            )
        )

    # 4. 写出 文案库.xlsx 与 preview.html
    export_copy_excel(excel_entries, export_dir / excel_filename, batch_id=batch_id)
    write_preview_html(
        export_dir / preview_filename,
        preview_entries,
        title=f"PushLab v2 · {eff_category} ({eff_language.upper()}) · {batch_id}",
        batch_id=batch_id,
        clusters=clusters,
        cta_presets=cta_presets,
        expected_sizes=expected_sizes,
        base_dir=export_dir,
        embed_images=embed_preview_images,
    )

    # 5. 生成并写出严格契约 export_manifest.json 与 delivery_bundle.json
    ordered_present = tuple(k for k, _ in CANONICAL_SPEC_ORDER if k in present_specs)
    format_list = ordered_present + ("xlsx", "html", "json")
    created_at = utc_now_iso()

    rel_files = sorted(
        p.relative_to(export_dir).as_posix()
        for p in export_dir.rglob("*")
        if p.is_file() and p.name not in {manifest_filename, bundle_filename}
    )
    rel_files_with_meta = tuple(sorted({*rel_files, manifest_filename, bundle_filename}))

    manifest_draft = ExportManifest(
        batch_id=batch_id,
        export_dir=str(export_dir.resolve()),
        format_list=format_list,
        files=rel_files_with_meta,
        manifest_hash="",
        created_at=created_at,
    )
    manifest_hash = compute_fingerprint(manifest_draft, exclude_fields=frozenset({"manifest_hash"}))
    manifest = manifest_draft.model_copy(update={"manifest_hash": manifest_hash})
    (export_dir / manifest_filename).write_text(manifest.model_dump_json(indent=2), encoding="utf-8")

    bundle = DeliveryBundle(
        batch_id=batch_id,
        category_id=eff_category,
        language_code=eff_language,
        provider_id=eff_provider,
        sets=tuple(finalized_sets),
        manifest=manifest,
        created_at=created_at,
    )
    (export_dir / bundle_filename).write_text(bundle.model_dump_json(indent=2), encoding="utf-8")
    return bundle
