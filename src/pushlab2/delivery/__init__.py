"""PushLab v2 Layer 4（delivery）统一导出入口。"""

from pushlab2.delivery.bundle import (
    CANONICAL_SPEC_ORDER,
    BundleItemInput,
    allocate_unique_bundle_dir,
    format_flat_filename,
    write_delivery_bundle,
)
from pushlab2.delivery.excel_exporter import CopyExcelEntry, export_copy_excel
from pushlab2.delivery.overlay_cta import (
    ButtonOverlayPostProcessor,
    OverlayApplyResult,
    OverlayConfig,
    load_overlay_font,
    wcag_contrast_ratio,
)
from pushlab2.delivery.pixel_qc import (
    CANONICAL_SPEC_KEYS,
    DEFAULT_TARGET_SIZES,
    DeliveredSetInspection,
    PhysicalIntegrityResult,
    SimilarityCluster,
    build_finalized_set_result,
    compute_color_histogram,
    compute_phash,
    detect_batch_similarity_clusters,
    histogram_similarity,
    inspect_delivered_set,
    phash_distance,
    resolve_expected_sizes,
    verify_physical_integrity,
)
from pushlab2.delivery.preview_html import (
    PreviewSetEntry,
    render_preview_html,
    write_preview_html,
)

__all__ = [
    "CANONICAL_SPEC_KEYS",
    "CANONICAL_SPEC_ORDER",
    "DEFAULT_TARGET_SIZES",
    "BundleItemInput",
    "ButtonOverlayPostProcessor",
    "CopyExcelEntry",
    "DeliveredSetInspection",
    "OverlayApplyResult",
    "OverlayConfig",
    "PhysicalIntegrityResult",
    "PreviewSetEntry",
    "SimilarityCluster",
    "allocate_unique_bundle_dir",
    "build_finalized_set_result",
    "compute_color_histogram",
    "compute_phash",
    "detect_batch_similarity_clusters",
    "export_copy_excel",
    "format_flat_filename",
    "histogram_similarity",
    "inspect_delivered_set",
    "load_overlay_font",
    "phash_distance",
    "render_preview_html",
    "resolve_expected_sizes",
    "verify_physical_integrity",
    "wcag_contrast_ratio",
    "write_delivery_bundle",
    "write_preview_html",
]
