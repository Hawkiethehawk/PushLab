"""共享几何后处理模块：``exact_ratio`` 与 ``safe_band_extract``。"""

from pushlab2.providers.geometry.exact_ratio import (
    ASPECT_DRIFT_LIMIT_PCT,
    NARROW_BUDGET_BYTES,
    WIDE_CEILING_BYTES,
    WIDE_SOFT_BUDGET_BYTES,
    ExactRatioResult,
    compress_png_to_budget,
    compute_aspect_drift_pct,
    finalize_exact_ratio,
    load_rgb_image,
)
from pushlab2.providers.geometry.safe_band import (
    DEFAULT_MAX_CENTERING_Y,
    DEFAULT_MIN_CENTERING_Y,
    SafeBandExtraction,
    clamp_centering_y,
    compute_safe_band_crop_box,
    extract_safe_band,
)

__all__ = [
    "ASPECT_DRIFT_LIMIT_PCT",
    "DEFAULT_MAX_CENTERING_Y",
    "DEFAULT_MIN_CENTERING_Y",
    "ExactRatioResult",
    "NARROW_BUDGET_BYTES",
    "SafeBandExtraction",
    "WIDE_CEILING_BYTES",
    "WIDE_SOFT_BUDGET_BYTES",
    "clamp_centering_y",
    "compress_png_to_budget",
    "compute_aspect_drift_pct",
    "compute_safe_band_crop_box",
    "extract_safe_band",
    "finalize_exact_ratio",
    "load_rgb_image",
]
