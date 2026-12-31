"""确定性零畸变、零填充 Safe-Band 安全带提取器。

支持原生宽画布（如 ``21:9`` ``1920x832``、``3:1`` ``2172x724``、``3:2`` ``1536x1024``）
无拉伸、无黑边裁剪并缩放至 PushLab 目标尺寸（``970x160`` / ``970x265`` / ``970x625`` / ``975x500``）。
垂直提取窗口中心 ``centering_y`` 严格钳制于 ``[0.45, 0.50]``，并支持可选顶部保护提示
（如主体头部/五官显著区域顶部边界）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from PIL import Image

from pushlab2.core.contracts import PixelObservation
from pushlab2.core.errors import ValidationBlockedError
from pushlab2.providers.base import atomic_write_bytes, compute_bytes_sha256
from pushlab2.providers.geometry.exact_ratio import compress_png_to_budget, load_rgb_image

DEFAULT_MIN_CENTERING_Y = 0.45
DEFAULT_MAX_CENTERING_Y = 0.50
DEFAULT_CENTERING_Y = 0.48


def clamp_centering_y(
    value: float,
    *,
    min_y: float = DEFAULT_MIN_CENTERING_Y,
    max_y: float = DEFAULT_MAX_CENTERING_Y,
) -> float:
    """将垂直裁剪中心比例钳制在 ``[min_y, max_y]`` 安全带内。"""
    if min_y > max_y:
        raise ValidationBlockedError(f"centering_y 边界无效: min={min_y} > max={max_y}")
    return max(min_y, min(max_y, float(value)))


def compute_safe_band_crop_box(
    raw_size: tuple[int, int],
    target_size: tuple[int, int],
    *,
    centering_y: float = DEFAULT_CENTERING_Y,
    protect_top_y_ratio: float | None = None,
    min_centering_y: float = DEFAULT_MIN_CENTERING_Y,
    max_centering_y: float = DEFAULT_MAX_CENTERING_Y,
) -> tuple[tuple[int, int, int, int], float]:
    """计算零畸变、零填充的 Safe-Band 裁剪框 ``(left, top, right, bottom)``。

    返回 ``(crop_box, clamped_centering_y)``，其中 ``clamped_centering_y`` 始终位于
    ``[min_centering_y, max_centering_y]``。
    """
    raw_w, raw_h = raw_size
    tgt_w, tgt_h = target_size
    if raw_w <= 0 or raw_h <= 0 or tgt_w <= 0 or tgt_h <= 0:
        raise ValidationBlockedError(f"Safe-Band 尺寸无效: raw={raw_size}, target={target_size}")

    clamped_cy = clamp_centering_y(centering_y, min_y=min_centering_y, max_y=max_centering_y)
    raw_ar = raw_w / raw_h
    tgt_ar = tgt_w / tgt_h

    if raw_ar <= tgt_ar:
        # 源图比目标图更高：全宽保留，垂直取安全带
        crop_w = raw_w
        crop_h = max(1, min(raw_h, round(raw_w / tgt_ar)))
        left = 0
        right = raw_w

        if protect_top_y_ratio is not None:
            protect_px = max(0, min(raw_h, round(raw_h * float(protect_top_y_ratio))))
            min_allowed_center = min_centering_y * raw_h
            max_allowed_center = max_centering_y * raw_h
            desired_center = clamped_cy * raw_h
            desired_top = desired_center - (crop_h / 2.0)
            if desired_top > protect_px:
                # 在合法 [min_centering_y, max_centering_y] 范围内尽量上移以保护主体顶部
                needed_center = protect_px + (crop_h / 2.0)
                clamped_center = max(min_allowed_center, min(max_allowed_center, needed_center))
                clamped_cy = clamp_centering_y(
                    clamped_center / raw_h, min_y=min_centering_y, max_y=max_centering_y
                )

        top = round((clamped_cy * raw_h) - (crop_h / 2.0))
        top = max(0, min(raw_h - crop_h, top))
        bottom = top + crop_h
    else:
        # 源图比目标图更宽：全高保留，水平居中裁剪
        crop_h = raw_h
        crop_w = max(1, min(raw_w, round(raw_h * tgt_ar)))
        top = 0
        bottom = raw_h
        left = max(0, min(raw_w - crop_w, round((raw_w - crop_w) / 2.0)))
        right = left + crop_w

    return (left, top, right, bottom), clamped_cy


@dataclass(frozen=True)
class SafeBandExtraction:
    """Safe-Band 裁剪与收口结果。"""

    png_bytes: bytes
    target_size: tuple[int, int]
    raw_size: tuple[int, int]
    crop_box: tuple[int, int, int, int]
    crop_fraction: float
    raw_aspect_ratio: float
    target_aspect_ratio: float
    centering_y: float
    distortion_pct: float
    padding: bool
    file_size_bytes: int
    sha256: str
    top_protected: bool
    observations: tuple[PixelObservation, ...]

    def to_metadata(self) -> dict[str, Any]:
        return {
            "geometry_mode": "safe_band_extract",
            "raw_size": list(self.raw_size),
            "target_size": list(self.target_size),
            "crop_box": list(self.crop_box),
            "crop_fraction": round(self.crop_fraction, 6),
            "raw_aspect_ratio": round(self.raw_aspect_ratio, 4),
            "target_aspect_ratio": round(self.target_aspect_ratio, 4),
            "centering_y": round(self.centering_y, 4),
            "distortion_pct": self.distortion_pct,
            "padding": self.padding,
            "top_protected": self.top_protected,
            "file_size_bytes": self.file_size_bytes,
            "sha256": self.sha256,
        }


def extract_safe_band(
    source: Image.Image | bytes | str | Path,
    target_size: tuple[int, int],
    *,
    spec_key: str = "",
    centering_y: float = DEFAULT_CENTERING_Y,
    protect_top_y_ratio: float | None = None,
    min_centering_y: float = DEFAULT_MIN_CENTERING_Y,
    max_centering_y: float = DEFAULT_MAX_CENTERING_Y,
    output_path: Path | str | None = None,
    min_raw_aspect_ratio: float | None = None,
) -> SafeBandExtraction:
    """从宽画布源图提取零畸变、零填充的 Safe-Band 区域并缩放至精确 ``target_size``。"""
    img = load_rgb_image(source)
    raw_w, raw_h = img.size
    tgt_w, tgt_h = target_size
    raw_ar = raw_w / raw_h
    tgt_ar = tgt_w / tgt_h

    crop_box, clamped_cy = compute_safe_band_crop_box(
        (raw_w, raw_h),
        target_size,
        centering_y=centering_y,
        protect_top_y_ratio=protect_top_y_ratio,
        min_centering_y=min_centering_y,
        max_centering_y=max_centering_y,
    )
    left, top, right, bottom = crop_box
    crop_w = right - left
    crop_h = bottom - top
    raw_area = float(raw_w * raw_h)
    crop_area = float(crop_w * crop_h)
    crop_fraction = max(0.0, min(1.0, 1.0 - (crop_area / raw_area)))

    top_protected = False
    if protect_top_y_ratio is not None:
        protect_px = max(0, min(raw_h, round(raw_h * float(protect_top_y_ratio))))
        top_protected = top <= protect_px

    cropped = img.crop(crop_box)
    resized = cropped if cropped.size == target_size else cropped.resize(target_size, Image.Resampling.LANCZOS)
    png_bytes, budget_obs = compress_png_to_budget(resized, target_size, spec_key=spec_key)

    observations: list[PixelObservation] = []
    if min_raw_aspect_ratio is not None:
        ok_ar = raw_ar >= min_raw_aspect_ratio
        observations.append(
            PixelObservation(
                spec_key=spec_key,
                check_id="safe_band_raw_aspect",
                passed=ok_ar,
                severity="info" if ok_ar else "warn",
                blocking=False,
                metric_value=round(raw_ar, 4),
                threshold=f">={min_raw_aspect_ratio}",
                message=(
                    f"源图宽高比 {raw_ar:.2f} 满足 Safe-Band 要求"
                    if ok_ar
                    else f"源图宽高比 {raw_ar:.2f} 低于推荐阈值 {min_raw_aspect_ratio}（非阻塞提示）"
                ),
            )
        )

    observations.append(
        PixelObservation(
            spec_key=spec_key,
            check_id="safe_band_extract",
            passed=True,
            severity="info",
            blocking=False,
            metric_value=round(crop_fraction, 4),
            threshold="centering_y in [0.45, 0.50], distortion_pct=0.0, padding=False",
            message=(
                f"Safe-Band 提取完成: crop_box={list(crop_box)}, "
                f"crop_fraction={crop_fraction:.3f}, centering_y={clamped_cy:.3f}"
            ),
        )
    )
    observations.extend(budget_obs)

    if output_path is not None:
        atomic_write_bytes(output_path, png_bytes)

    return SafeBandExtraction(
        png_bytes=png_bytes,
        target_size=target_size,
        raw_size=(raw_w, raw_h),
        crop_box=crop_box,
        crop_fraction=crop_fraction,
        raw_aspect_ratio=raw_ar,
        target_aspect_ratio=tgt_ar,
        centering_y=clamped_cy,
        distortion_pct=0.0,
        padding=False,
        file_size_bytes=len(png_bytes),
        sha256=compute_bytes_sha256(png_bytes),
        top_protected=top_protected,
        observations=tuple(observations),
    )
