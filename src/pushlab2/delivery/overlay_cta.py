"""可选的 CTA 按钮前景叠层后处理器（默认关闭）。

设计约束：
- ``ButtonOverlayPostProcessor`` 默认关闭（``enabled=False``），仅在按引擎或规格显式启用时执行；
- 几何参数、对比度阈值与形状/材质 ID 从 ``cta_presets.yaml``（``CtaPresetsConfig``）读取；
- 跨 Windows/Linux 自动探测粗体无衬线字体并安全回退，保证输出与输入尺寸完全一致。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
import shutil

from PIL import Image, ImageDraw, ImageFont

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import CtaPresetsConfig, GeometrySlotSpec

_CANDIDATE_FONTS: tuple[str, ...] = (
    # Windows 常见粗体 / 多语种字体
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/malgunbd.ttf",
    "C:/Windows/Fonts/msgothic.ttc",
    "C:/Windows/Fonts/meiryob.ttc",
    # Linux 常见字体
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
)


def _parse_hex_rgb(hex_color: str, fallback: tuple[int, int, int] = (30, 64, 175)) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    if len(cleaned) != 6:
        return fallback
    try:
        return int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16)
    except ValueError:
        return fallback


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _channel(val: int) -> float:
        s = val / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def wcag_contrast_ratio(color_a: tuple[int, int, int], color_b: tuple[int, int, int]) -> float:
    """计算两个 RGB 颜色之间的 WCAG 2.1 对比度。"""
    la = _relative_luminance(color_a)
    lb = _relative_luminance(color_b)
    lighter, darker = (la, lb) if la >= lb else (lb, la)
    return (lighter + 0.05) / (darker + 0.05)


def _ensure_high_contrast_text_color(
    bg_rgb: tuple[int, int, int],
    preferred_text_hex: str,
    min_contrast: float,
) -> tuple[int, int, int]:
    preferred = _parse_hex_rgb(preferred_text_hex, (255, 255, 255))
    if wcag_contrast_ratio(bg_rgb, preferred) >= min_contrast:
        return preferred
    white = (255, 255, 255)
    dark = (17, 24, 39)
    return white if wcag_contrast_ratio(bg_rgb, white) >= wcag_contrast_ratio(bg_rgb, dark) else dark


def _shift_rgb(rgb: tuple[int, int, int], delta: int) -> tuple[int, int, int]:
    return (
        max(0, min(255, rgb[0] + delta)),
        max(0, min(255, rgb[1] + delta)),
        max(0, min(255, rgb[2] + delta)),
    )


def load_overlay_font(
    font_size: int,
    *,
    preferred_font_path: str | Path | None = None,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """按优先级加载粗体无衬线字体，跨 Windows/Linux 安全回退。"""
    candidates: list[str] = []
    if preferred_font_path:
        candidates.append(str(preferred_font_path))
    candidates.extend(_CANDIDATE_FONTS)

    for candidate in candidates:
        path = Path(candidate)
        if not path.exists() or not path.is_file():
            continue
        try:
            return ImageFont.truetype(str(path), size=max(10, int(font_size)))
        except OSError:
            continue

    try:
        return ImageFont.load_default(size=max(10, int(font_size)))
    except TypeError:
        return ImageFont.load_default()


@dataclass(frozen=True)
class OverlayConfig:
    """CTA 叠层后处理配置（默认 ``enabled=False``）。"""

    enabled: bool = False
    provider_overrides: Mapping[str, bool] = field(default_factory=dict)
    enabled_specs: tuple[str, ...] = ("exact_160", "exact_265")
    shape_id: str = "pill"
    material_id: str = "matte_lacquer"
    bg_hex: str = "#1E40AF"
    text_hex: str = "#FFFFFF"
    font_path: str | None = None
    width_pct: float | None = None
    height_pct: float | None = None
    right_inset_pct: float | None = None
    safe_margin_top_bottom_pct: float | None = None


@dataclass(frozen=True)
class OverlayApplyResult:
    """单文件 CTA 叠层处理结果。"""

    applied: bool
    output_path: str
    spec_key: str
    provider_id: str
    button_box: tuple[int, int, int, int] | None = None


class ButtonOverlayPostProcessor:
    """默认关闭的可选 CTA 按钮前景叠层后处理器。"""

    def __init__(
        self,
        config: OverlayConfig | None = None,
        *,
        cta_presets: CtaPresetsConfig | None = None,
        config_dir: Path | str | None = None,
    ) -> None:
        self.config = config or OverlayConfig()
        if cta_presets is not None:
            self._presets = cta_presets
        else:
            resolved_dir = Path(config_dir) if config_dir is not None else _default_config_dir()
            self._presets = ConfigLoader(resolved_dir).load_cta_presets()

        self._valid_shapes = {s.shape_id for s in self._presets.shapes}
        self._valid_materials = {m.material_id for m in self._presets.materials}

    @property
    def presets(self) -> CtaPresetsConfig:
        return self._presets

    def should_apply(self, provider_id: str, spec_key: str) -> bool:
        """判断当前 ``(provider_id, spec_key)`` 是否显式启用叠层。"""
        enabled = self.config.provider_overrides.get(provider_id, self.config.enabled)
        if not enabled:
            return False
        return spec_key in self.config.enabled_specs

    def _compute_button_box(
        self,
        canvas_size: tuple[int, int],
        slot: GeometrySlotSpec | None,
    ) -> tuple[int, int, int, int]:
        cw, ch = canvas_size
        if slot and slot.width_pct_range:
            w_pct = (
                self.config.width_pct
                if self.config.width_pct is not None
                else sum(slot.width_pct_range) / 2.0
            )
        else:
            w_pct = self.config.width_pct if self.config.width_pct is not None else 32.0

        if slot and slot.height_pct_range:
            h_pct = (
                self.config.height_pct
                if self.config.height_pct is not None
                else sum(slot.height_pct_range) / 2.0
            )
        else:
            h_pct = self.config.height_pct if self.config.height_pct is not None else 42.0

        r_inset_pct = (
            self.config.right_inset_pct
            if self.config.right_inset_pct is not None
            else (slot.right_inset_pct if slot and slot.right_inset_pct is not None else 3.0)
        )
        tb_margin_pct = (
            self.config.safe_margin_top_bottom_pct
            if self.config.safe_margin_top_bottom_pct is not None
            else (
                slot.safe_margin_top_bottom_pct
                if slot and slot.safe_margin_top_bottom_pct is not None
                else 10.0
            )
        )

        btn_w = max(80, min(cw - 16, int(round(cw * w_pct / 100.0))))
        max_h = max(24, int(round(ch * (1.0 - 2.0 * tb_margin_pct / 100.0))))
        btn_h = max(24, min(max_h, int(round(ch * h_pct / 100.0))))
        right_inset = max(4, int(round(cw * r_inset_pct / 100.0)))

        x1 = cw - right_inset
        x0 = max(4, x1 - btn_w)
        y0 = (ch - btn_h) // 2
        y1 = y0 + btn_h
        return x0, y0, x1, y1

    def _fit_font_and_label(
        self,
        draw: ImageDraw.ImageDraw,
        label: str,
        max_width: int,
        max_height: int,
    ) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, str]:
        text = " ".join(label.strip().split()) or "OPEN"
        start_size = max(12, int(round(max_height * 0.48)))
        for size in range(start_size, 11, -2):
            font = load_overlay_font(size, preferred_font_path=self.config.font_path)
            bbox = draw.textbbox((0, 0), text, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            if tw <= max_width and th <= max_height * 0.85:
                return font, text
        fallback_font = load_overlay_font(12, preferred_font_path=self.config.font_path)
        return fallback_font, text

    def render_on_image(
        self,
        image: Image.Image,
        *,
        cta_label: str,
        spec_key: str,
        bg_hex: str | None = None,
        text_hex: str | None = None,
        shape_id: str | None = None,
        material_id: str | None = None,
    ) -> tuple[Image.Image, tuple[int, int, int, int]]:
        """在内存图像上绘制 2x 超采样高对比度 CTA 叠层，严格保持原始像素尺寸。"""
        orig_mode = image.mode
        base = image.convert("RGBA")
        cw, ch = base.size
        slot = self._presets.geometry_slots.get(spec_key)
        x0, y0, x1, y1 = self._compute_button_box((cw, ch), slot)

        eff_shape = shape_id or self.config.shape_id
        if eff_shape not in self._valid_shapes:
            eff_shape = "pill"
        eff_material = material_id or self.config.material_id
        if eff_material not in self._valid_materials:
            eff_material = "matte_lacquer"

        bg_rgb = _parse_hex_rgb(bg_hex or self.config.bg_hex)
        if eff_shape == "neon_outline_tag":
            fill_rgb = (15, 23, 42)
            accent_rgb = bg_rgb
        else:
            fill_rgb = bg_rgb
            accent_rgb = _shift_rgb(bg_rgb, 45)

        txt_rgb = _ensure_high_contrast_text_color(
            fill_rgb,
            text_hex or self.config.text_hex,
            self._presets.min_white_text_contrast,
        )

        # 2x 超采样渲染平滑抗锯齿按钮
        scale = 2
        overlay = Image.new("RGBA", (cw * scale, ch * scale), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        sx0, sy0, sx1, sy1 = x0 * scale, y0 * scale, x1 * scale, y1 * scale
        bw = sx1 - sx0
        bh = sy1 - sy0
        radius = bh // 2 if eff_shape == "pill" else max(8, bh // 4)
        skew = max(10, bh // 4) if eff_shape == "angled_badge" else 0

        # 投影增强前景可读性
        shadow_offset = max(4, bh // 18)
        shadow_color = (0, 0, 0, 95)
        if eff_shape == "angled_badge":
            s_poly = [
                (sx0 + skew, sy0 + shadow_offset),
                (sx1, sy0 + shadow_offset),
                (sx1 - skew, sy1 + shadow_offset),
                (sx0, sy1 + shadow_offset),
            ]
            draw.polygon(s_poly, fill=shadow_color)
        else:
            draw.rounded_rectangle(
                (sx0, sy0 + shadow_offset, sx1, sy1 + shadow_offset),
                radius=radius,
                fill=shadow_color,
            )

        # 主体形状
        if eff_shape == "angled_badge":
            poly = [(sx0 + skew, sy0), (sx1, sy0), (sx1 - skew, sy1), (sx0, sy1)]
            draw.polygon(poly, fill=(*fill_rgb, 248), outline=(*accent_rgb, 235))
        elif eff_shape == "beveled_3d_key":
            lip = max(6, bh // 11)
            lip_rgb = _shift_rgb(fill_rgb, -48)
            draw.rounded_rectangle((sx0, sy0 + lip, sx1, sy1), radius=radius, fill=(*lip_rgb, 255))
            draw.rounded_rectangle(
                (sx0, sy0, sx1, sy1 - lip // 2),
                radius=radius,
                fill=(*fill_rgb, 255),
                outline=(*_shift_rgb(fill_rgb, 36), 230),
                width=max(2, scale),
            )
        elif eff_shape == "neon_outline_tag":
            draw.rounded_rectangle(
                (sx0, sy0, sx1, sy1),
                radius=radius,
                fill=(*fill_rgb, 238),
                outline=(*accent_rgb, 255),
                width=max(4, scale * 2),
            )
            inset = max(6, bh // 14)
            draw.rounded_rectangle(
                (sx0 + inset, sy0 + inset, sx1 - inset, sy1 - inset),
                radius=max(4, radius - inset),
                outline=(*_shift_rgb(accent_rgb, 40), 190),
                width=max(2, scale),
            )
        else:
            # pill / jelly_block
            outline_alpha = 200 if eff_shape == "jelly_block" else 165
            draw.rounded_rectangle(
                (sx0, sy0, sx1, sy1),
                radius=radius,
                fill=(*fill_rgb, 248),
                outline=(*_shift_rgb(fill_rgb, 42), outline_alpha),
                width=max(2, scale),
            )

        # 材质高光层
        if eff_material in {"polished_resin", "warm_glaze", "jelly_block"}:
            pad_x = max(12, int(bw * 0.12))
            draw.rounded_rectangle(
                (sx0 + pad_x, sy0 + max(6, bh // 12), sx1 - pad_x, sy0 + max(12, int(bh * 0.30))),
                radius=max(4, bh // 8),
                fill=(255, 255, 255, 72 if eff_material == "polished_resin" else 48),
            )
        elif eff_material == "brushed_metal":
            for offset in range(int(bh * 0.18), int(bh * 0.85), max(4, scale * 3)):
                alpha = 20 if (offset // (scale * 3)) % 2 == 0 else 8
                draw.line((sx0 + radius // 2, sy0 + offset, sx1 - radius // 2, sy0 + offset), fill=(255, 255, 255, alpha), width=1)
        elif eff_material == "neon_glass":
            draw.rounded_rectangle(
                (sx0 - 2, sy0 - 2, sx1 + 2, sy1 + 2),
                radius=radius + 2,
                outline=(*_shift_rgb(accent_rgb, 55), 140),
                width=max(2, scale * 2),
            )

        # 居中粗体文案
        font, fitted_text = self._fit_font_and_label(
            draw,
            cta_label,
            max_width=int(bw * 0.80),
            max_height=int(bh * 0.72),
        )
        cx = (sx0 + sx1) / 2.0
        cy = (sy0 + sy1) / 2.0
        draw.text((cx, cy), fitted_text, font=font, fill=(*txt_rgb, 255), anchor="mm")

        downsampled = overlay.resize((cw, ch), Image.Resampling.LANCZOS)
        composited = Image.alpha_composite(base, downsampled)
        if orig_mode == "RGBA":
            return composited, (x0, y0, x1, y1)
        return composited.convert(orig_mode if orig_mode in {"RGB", "L"} else "RGB"), (x0, y0, x1, y1)

    def process_file(
        self,
        input_path: str | Path,
        output_path: str | Path | None = None,
        *,
        provider_id: str,
        spec_key: str,
        cta_label: str,
        bg_hex: str | None = None,
        text_hex: str | None = None,
        shape_id: str | None = None,
        material_id: str | None = None,
    ) -> OverlayApplyResult:
        """按引擎与规格策略可选处理文件；默认关闭时不修改像素。"""
        src = Path(input_path)
        dst = Path(output_path) if output_path is not None else src

        if not self.should_apply(provider_id, spec_key):
            if src.resolve() != dst.resolve():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            return OverlayApplyResult(
                applied=False,
                output_path=str(dst),
                spec_key=spec_key,
                provider_id=provider_id,
                button_box=None,
            )

        with Image.open(src) as raw:
            raw.load()
            rendered, box = self.render_on_image(
                raw,
                cta_label=cta_label,
                spec_key=spec_key,
                bg_hex=bg_hex,
                text_hex=text_hex,
                shape_id=shape_id,
                material_id=material_id,
            )

        dst.parent.mkdir(parents=True, exist_ok=True)
        rendered.save(dst, format="PNG")
        return OverlayApplyResult(
            applied=True,
            output_path=str(dst),
            spec_key=spec_key,
            provider_id=provider_id,
            button_box=box,
        )


def _default_config_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "config"
