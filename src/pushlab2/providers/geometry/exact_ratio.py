"""精确比例全幅收口与共享 PNG 体积预算压缩辅助。

规则：
- 校验原始比例与目标比例偏差 ``<= 2.5%``；
- 采用全幅 ``LANCZOS`` 缩放至精确目标尺寸（零裁剪、零填充、零黑边）；
- PNG 压缩预算（非阻塞观察 ``blocking=False``）：
  - 窄图（``exact_160`` / ``exact_265``）：``<= 500 KB``；
  - 宽图（``exact_500`` / ``exact_625``）：软目标 ``<= 700 KB``，上限 ``<= 850 KB``。
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from pushlab2.core.contracts import PixelObservation
from pushlab2.core.errors import ValidationBlockedError
from pushlab2.providers.base import (
    NARROW_SPEC_KEYS,
    atomic_write_bytes,
    compute_bytes_sha256,
)

ASPECT_DRIFT_LIMIT_PCT = 2.5
NARROW_BUDGET_BYTES = 500 * 1024
WIDE_SOFT_BUDGET_BYTES = 700 * 1024
WIDE_CEILING_BYTES = 850 * 1024


def load_rgb_image(source: Image.Image | bytes | str | Path) -> Image.Image:
    """将 PIL 图像、字节或文件路径统一载入为无透明黑边的 RGB ``Image``。"""
    if isinstance(source, Image.Image):
        img = source.copy()
    elif isinstance(source, (bytes, bytearray)):
        with Image.open(BytesIO(bytes(source))) as opened:
            opened.load()
            img = opened.copy()
    else:
        with Image.open(Path(source)) as opened:
            opened.load()
            img = opened.copy()

    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        # 若存在透明通道，按中性白底合成避免黑边
        alpha_min, _ = rgba.getchannel("A").getextrema()
        if alpha_min < 255:
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            img = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            img = rgba.convert("RGB")
    elif img.mode != "RGB":
        img = img.convert("RGB")
    return img


def compute_aspect_drift_pct(raw_size: tuple[int, int], target_size: tuple[int, int]) -> float:
    """计算原始画面与目标画面的宽高比相对偏差百分比。"""
    raw_w, raw_h = raw_size
    tgt_w, tgt_h = target_size
    if raw_w <= 0 or raw_h <= 0 or tgt_w <= 0 or tgt_h <= 0:
        raise ValidationBlockedError(f"图像尺寸无效: raw={raw_size}, target={target_size}")
    raw_ar = raw_w / raw_h
    tgt_ar = tgt_w / tgt_h
    return abs(raw_ar - tgt_ar) / tgt_ar * 100.0


def _encode_png(image: Image.Image, *, compress_level: int = 9) -> bytes:
    buf = BytesIO()
    image.save(buf, format="PNG", optimize=True, compress_level=compress_level)
    return buf.getvalue()


def _is_narrow_target(target_size: tuple[int, int], spec_key: str) -> bool:
    if spec_key in NARROW_SPEC_KEYS:
        return True
    tgt_w, tgt_h = target_size
    return tgt_h > 0 and (tgt_w / tgt_h) >= 3.0


def compress_png_to_budget(
    image: Image.Image,
    target_size: tuple[int, int],
    *,
    spec_key: str = "",
) -> tuple[bytes, tuple[PixelObservation, ...]]:
    """无损优先压缩 PNG，超预算时尝试高质量调色板量化并返回非阻塞预算观察。"""
    is_narrow = _is_narrow_target(target_size, spec_key)
    soft_budget = NARROW_BUDGET_BYTES if is_narrow else WIDE_SOFT_BUDGET_BYTES
    ceiling_budget = NARROW_BUDGET_BYTES if is_narrow else WIDE_CEILING_BYTES

    best_bytes = _encode_png(image, compress_level=9)
    method = "lossless_rgb"

    if len(best_bytes) > soft_budget:
        for colors in (256, 192, 128):
            quantized = image.quantize(
                colors=colors,
                method=Image.Quantize.FASTOCTREE,
                dither=Image.Dither.FLOYDSTEINBERG,
            )
            candidate = _encode_png(quantized, compress_level=9)
            if len(candidate) < len(best_bytes):
                best_bytes = candidate
                method = f"quantized_{colors}"
            if len(best_bytes) <= soft_budget:
                break

    size_bytes = len(best_bytes)
    size_kb = round(size_bytes / 1024.0, 2)
    if size_bytes <= soft_budget:
        obs = PixelObservation(
            spec_key=spec_key,
            check_id="png_size_budget",
            passed=True,
            severity="info",
            blocking=False,
            metric_value=size_kb,
            threshold=f"<={soft_budget // 1024}KB",
            message=f"PNG 体积达标（{size_kb}KB，编码 {method}）",
        )
    elif size_bytes <= ceiling_budget:
        obs = PixelObservation(
            spec_key=spec_key,
            check_id="png_size_budget",
            passed=True,
            severity="warn",
            blocking=False,
            metric_value=size_kb,
            threshold=f"soft<={soft_budget // 1024}KB, ceiling<={ceiling_budget // 1024}KB",
            message=f"PNG 高于软目标但未超过上限（{size_kb}KB，编码 {method}）",
        )
    else:
        obs = PixelObservation(
            spec_key=spec_key,
            check_id="png_size_budget",
            passed=False,
            severity="warn",
            blocking=False,
            metric_value=size_kb,
            threshold=f"<={ceiling_budget // 1024}KB",
            message=f"PNG 超出体积预算（{size_kb}KB，编码 {method}，非阻塞提示）",
        )

    return best_bytes, (obs,)


@dataclass(frozen=True)
class ExactRatioResult:
    """精确比例全幅收口结果与元数据。"""

    png_bytes: bytes
    target_size: tuple[int, int]
    raw_size: tuple[int, int]
    aspect_drift_pct: float
    padding: bool
    crop_applied: bool
    file_size_bytes: int
    sha256: str
    observations: tuple[PixelObservation, ...]

    def to_metadata(self) -> dict[str, Any]:
        return {
            "geometry_mode": "exact_ratio",
            "raw_size": list(self.raw_size),
            "target_size": list(self.target_size),
            "aspect_drift_pct": round(self.aspect_drift_pct, 4),
            "padding": self.padding,
            "crop_applied": self.crop_applied,
            "file_size_bytes": self.file_size_bytes,
            "sha256": self.sha256,
        }


def finalize_exact_ratio(
    source: Image.Image | bytes | str | Path,
    target_size: tuple[int, int],
    *,
    spec_key: str = "",
    max_drift_pct: float = ASPECT_DRIFT_LIMIT_PCT,
    output_path: Path | str | None = None,
    strict_drift: bool = False,
) -> ExactRatioResult:
    """对原生等比例图片执行全幅 ``LANCZOS`` 收口（零裁剪、零填充、零黑边）。"""
    img = load_rgb_image(source)
    raw_size = img.size
    drift_pct = compute_aspect_drift_pct(raw_size, target_size)

    if drift_pct > max_drift_pct and strict_drift:
        raise ValidationBlockedError(
            f"exact_ratio 比例偏差超限: {drift_pct:.2f}% > {max_drift_pct:.2f}%",
            details={"spec_key": spec_key, "raw_size": list(raw_size), "target_size": list(target_size)},
        )

    drift_obs = PixelObservation(
        spec_key=spec_key,
        check_id="aspect_drift",
        passed=drift_pct <= max_drift_pct,
        severity="info" if drift_pct <= max_drift_pct else "warn",
        blocking=False,
        metric_value=round(drift_pct, 4),
        threshold=f"<={max_drift_pct}%",
        message=(
            f"宽高比偏差 {drift_pct:.2f}% 符合 exact_ratio 要求"
            if drift_pct <= max_drift_pct
            else f"宽高比偏差 {drift_pct:.2f}% 超过 {max_drift_pct:.2f}%（非阻塞提示）"
        ),
    )

    resized = img if img.size == target_size else img.resize(target_size, Image.Resampling.LANCZOS)
    png_bytes, budget_obs = compress_png_to_budget(resized, target_size, spec_key=spec_key)
    if output_path is not None:
        atomic_write_bytes(output_path, png_bytes)

    return ExactRatioResult(
        png_bytes=png_bytes,
        target_size=target_size,
        raw_size=raw_size,
        aspect_drift_pct=drift_pct,
        padding=False,
        crop_applied=False,
        file_size_bytes=len(png_bytes),
        sha256=compute_bytes_sha256(png_bytes),
        observations=(drift_obs, *budget_obs),
    )
