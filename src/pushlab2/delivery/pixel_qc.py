"""Stage 5 物理完整性校验、非阻塞像素 QC 与批次 pHash/直方图聚类（Layer 4 / D8）。

核心红线（D8）：
- 仅对物理完整性硬阻断（``blocking=True``）：文件缺失/不可读、图像损坏/不可解码、
  最终像素尺寸与目标规范尺寸不完全一致。
- 所有美学/预算/边界/接缝/批次相似度聚类提示均输出 ``PixelObservation(blocking=False)``。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

from pushlab2.core.contracts import (
    CtaPresetsConfig,
    FinalizedAsset,
    FinalizedSetResult,
    PixelObservation,
)

# 规范规格顺序与默认像素目标（可通过 cta_presets 覆盖）
CANONICAL_SPEC_KEYS: tuple[str, ...] = ("exact_160", "exact_265", "exact_625", "exact_500")
DEFAULT_TARGET_SIZES: dict[str, tuple[int, int]] = {
    "exact_160": (970, 160),
    "exact_265": (970, 265),
    "exact_625": (970, 625),
    "exact_500": (975, 500),
}

_PHASH_DCT_CACHE: dict[int, np.ndarray] = {}


@dataclass(frozen=True)
class PhysicalIntegrityResult:
    """单个交付文件的物理完整性校验结果。"""

    spec_key: str
    file_path: str
    ok: bool
    width: int | None
    height: int | None
    file_size_bytes: int
    sha256: str
    observations: tuple[PixelObservation, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class SimilarityCluster:
    """批次内相似图簇（基于 pHash 与颜色直方图）。"""

    cluster_id: str
    spec_key: str
    member_ids: tuple[str, ...]
    min_phash_distance: int
    max_hist_similarity: float
    reason: str
    member_paths: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DeliveredSetInspection:
    """一套交付物料（最多 4 规格）的完整检查结果。"""

    physical_ok: bool
    assets: dict[str, PhysicalIntegrityResult]
    observations: tuple[PixelObservation, ...]


def resolve_expected_sizes(
    *,
    expected_sizes: Mapping[str, tuple[int, int]] | None = None,
    cta_presets: CtaPresetsConfig | None = None,
) -> dict[str, tuple[int, int]]:
    """从显式映射或 ``cta_presets.yaml`` 解析各规格目标像素尺寸。"""
    if expected_sizes is not None:
        return {k: (int(v[0]), int(v[1])) for k, v in expected_sizes.items()}
    if cta_presets is not None:
        return {
            key: (int(slot.target_size[0]), int(slot.target_size[1]))
            for key, slot in cta_presets.geometry_slots.items()
        }
    return dict(DEFAULT_TARGET_SIZES)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dct_matrix(n: int) -> np.ndarray:
    cached = _PHASH_DCT_CACHE.get(n)
    if cached is not None:
        return cached
    k = np.arange(n, dtype=np.float64)[:, None]
    i = np.arange(n, dtype=np.float64)[None, :]
    mat = np.cos(np.pi * (2.0 * i + 1.0) * k / (2.0 * n))
    mat *= np.sqrt(2.0 / n)
    mat[0, :] *= 1.0 / np.sqrt(2.0)
    _PHASH_DCT_CACHE[n] = mat
    return mat


def _open_rgb_image(image_or_path: Image.Image | str | Path) -> Image.Image:
    if isinstance(image_or_path, Image.Image):
        return ImageOps.exif_transpose(image_or_path).convert("RGB")
    with Image.open(image_or_path) as raw:
        raw.load()
        return ImageOps.exif_transpose(raw).convert("RGB")


def compute_phash(image_or_path: Image.Image | str | Path, *, hash_size: int = 8) -> str:
    """计算图像的标准 2D DCT 感知哈希（默认 8x8 -> 16 位十六进制字符串）。"""
    if hash_size < 4 or hash_size > 16:
        raise ValueError("hash_size 必须在 [4, 16] 范围内")
    if isinstance(image_or_path, Image.Image):
        gray = ImageOps.exif_transpose(image_or_path).convert("L")
    else:
        with Image.open(image_or_path) as raw:
            raw.load()
            gray = ImageOps.exif_transpose(raw).convert("L")

    sample_n = hash_size * 4
    resized = gray.resize((sample_n, sample_n), Image.Resampling.LANCZOS)
    pixels = np.asarray(resized, dtype=np.float64)
    c = _dct_matrix(sample_n)
    dct = c @ pixels @ c.T
    low = dct[:hash_size, :hash_size].flatten()
    # 排除直流分量 [0, 0] 后取中位数作为阈值
    median_val = float(np.median(low[1:]))
    bits = low > median_val
    value = 0
    for bit in bits:
        value = (value << 1) | int(bool(bit))
    hex_len = (hash_size * hash_size + 3) // 4
    return f"{value:0{hex_len}x}"


def phash_distance(hash_a: str, hash_b: str) -> int:
    """计算两个十六进制 pHash 之间的汉明距离。"""
    if len(hash_a) != len(hash_b):
        raise ValueError(f"pHash 长度不一致: {len(hash_a)} vs {len(hash_b)}")
    diff = int(hash_a, 16) ^ int(hash_b, 16)
    return diff.bit_count()


def compute_color_histogram(
    image_or_path: Image.Image | str | Path,
    *,
    bins_per_channel: int = 16,
) -> np.ndarray:
    """计算 L1 归一化的 RGB 颜色直方图向量。"""
    rgb = _open_rgb_image(image_or_path)
    arr = np.asarray(rgb, dtype=np.uint8)
    parts: list[np.ndarray] = []
    for channel in range(3):
        hist, _ = np.histogram(arr[:, :, channel], bins=bins_per_channel, range=(0, 256))
        parts.append(hist.astype(np.float64))
    vec = np.concatenate(parts)
    total = float(vec.sum())
    if total > 0.0:
        vec /= total
    return vec


def histogram_similarity(hist_a: np.ndarray, hist_b: np.ndarray) -> float:
    """计算两个归一化颜色直方图的交集相似度（范围 [0.0, 1.0]）。"""
    if hist_a.shape != hist_b.shape:
        raise ValueError(f"直方图维度不一致: {hist_a.shape} vs {hist_b.shape}")
    return float(np.minimum(hist_a, hist_b).sum())


def _non_blocking_pixel_observations(
    rgb: Image.Image,
    *,
    spec_key: str,
    file_size_bytes: int,
    soft_max_bytes: int,
    soft_min_bytes: int,
) -> list[PixelObservation]:
    """计算全部非阻塞像素观察指标（D8：恒为 ``blocking=False``）。"""
    observations: list[PixelObservation] = []
    arr = np.asarray(rgb, dtype=np.float32)
    h, w, _ = arr.shape

    # 1. 文件体积软预算
    if file_size_bytes > soft_max_bytes:
        observations.append(
            PixelObservation(
                spec_key=spec_key,
                check_id="file_size_soft_budget",
                passed=False,
                severity="warn",
                blocking=False,
                metric_value=float(file_size_bytes),
                threshold=f"<={soft_max_bytes}",
                message=f"文件体积 {file_size_bytes}B 超出软预算 {soft_max_bytes}B（非阻塞提示）",
            )
        )
    elif file_size_bytes < soft_min_bytes:
        observations.append(
            PixelObservation(
                spec_key=spec_key,
                check_id="file_size_soft_budget",
                passed=False,
                severity="info",
                blocking=False,
                metric_value=float(file_size_bytes),
                threshold=f">={soft_min_bytes}",
                message=f"文件体积 {file_size_bytes}B 偏小，可能存在画面过空风险（非阻塞提示）",
            )
        )
    else:
        observations.append(
            PixelObservation(
                spec_key=spec_key,
                check_id="file_size_soft_budget",
                passed=True,
                severity="info",
                blocking=False,
                metric_value=float(file_size_bytes),
                threshold=f"{soft_min_bytes}..{soft_max_bytes}",
                message="文件体积在软预算范围内",
            )
        )

    # 2. 边缘贴边高对比度密度提示
    gray = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
    border_y = max(2, int(round(h * 0.03)))
    border_x = max(2, int(round(w * 0.03)))
    grad_x = np.abs(np.diff(gray, axis=1))
    grad_y = np.abs(np.diff(gray, axis=0))
    interior_grad = float(np.mean(grad_x)) * 0.5 + float(np.mean(grad_y)) * 0.5

    top_energy = float(np.mean(np.abs(np.diff(gray[:border_y, :], axis=1)))) if border_y > 0 else 0.0
    bottom_energy = float(np.mean(np.abs(np.diff(gray[-border_y:, :], axis=1)))) if border_y > 0 else 0.0
    left_energy = float(np.mean(np.abs(np.diff(gray[:, :border_x], axis=0)))) if border_x > 0 else 0.0
    right_energy = float(np.mean(np.abs(np.diff(gray[:, -border_x:], axis=0)))) if border_x > 0 else 0.0
    edge_peak = max(top_energy, bottom_energy, left_energy, right_energy)
    edge_ratio = edge_peak / max(interior_grad, 1.0)
    edge_warn = edge_peak > 22.0 and edge_ratio > 2.6
    observations.append(
        PixelObservation(
            spec_key=spec_key,
            check_id="edge_proximity",
            passed=not edge_warn,
            severity="warn" if edge_warn else "info",
            blocking=False,
            metric_value=round(edge_ratio, 3),
            threshold="<=2.6",
            message=(
                f"边缘区域梯度偏高（比值 {edge_ratio:.2f}），建议复核主元素是否贴边（非阻塞）"
                if edge_warn
                else "边缘留白能量正常"
            ),
        )
    )

    # 3. 垂直拼接接缝提示（检测列间突变峰值）
    if w >= 8:
        col_diff = np.mean(np.abs(arr[:, 1:, :] - arr[:, :-1, :]), axis=(0, 2))
        max_col = float(np.max(col_diff))
        med_col = float(np.median(col_diff))
        seam_ratio = max_col / max(med_col, 1.0)
        seam_col = int(np.argmax(col_diff)) + 1
        seam_warn = max_col > 24.0 and seam_ratio > 6.0
        observations.append(
            PixelObservation(
                spec_key=spec_key,
                check_id="vertical_seam_hint",
                passed=not seam_warn,
                severity="warn" if seam_warn else "info",
                blocking=False,
                metric_value=round(seam_ratio, 3),
                threshold="<=6.0",
                message=(
                    f"第 {seam_col} 列附近存在垂直突变（比值 {seam_ratio:.2f}），疑似接缝（非阻塞）"
                    if seam_warn
                    else "未检测到明显垂直拼接接缝"
                ),
            )
        )

    # 4. 画面单色/平坦提示
    overall_std = float(np.std(gray))
    flat_warn = overall_std < 4.0
    observations.append(
        PixelObservation(
            spec_key=spec_key,
            check_id="color_variance_hint",
            passed=not flat_warn,
            severity="info",
            blocking=False,
            metric_value=round(overall_std, 3),
            threshold=">=4.0",
            message=(
                f"画面灰度标准差仅 {overall_std:.2f}，内容可能过于单调（非阻塞）"
                if flat_warn
                else "画面对比度与层次正常"
            ),
        )
    )

    return observations


def verify_physical_integrity(
    file_path: str | Path,
    expected_size: tuple[int, int],
    *,
    spec_key: str,
    soft_max_bytes: int = 1_500_000,
    soft_min_bytes: int = 10_000,
    include_non_blocking_hints: bool = True,
) -> PhysicalIntegrityResult:
    """对单个输出图像执行物理完整性硬校验（D8）。

    硬阻断（``blocking=True``）仅限：
    1. 文件缺失或不可读；
    2. 图像损坏无法解码；
    3. 实际像素宽高与 ``expected_size`` 不一致。
    """
    path = Path(file_path)
    path_str = str(path)
    expected_w, expected_h = int(expected_size[0]), int(expected_size[1])

    if not path.exists() or not path.is_file():
        obs = PixelObservation(
            spec_key=spec_key,
            check_id="file_exists",
            passed=False,
            severity="error",
            blocking=True,
            message=f"文件缺失或不可访问: {path}",
        )
        return PhysicalIntegrityResult(
            spec_key=spec_key,
            file_path=path_str,
            ok=False,
            width=None,
            height=None,
            file_size_bytes=0,
            sha256="",
            observations=(obs,),
            error=obs.message,
        )

    try:
        file_size = int(path.stat().st_size)
        sha = _sha256_file(path)
    except OSError as exc:
        obs = PixelObservation(
            spec_key=spec_key,
            check_id="file_readable",
            passed=False,
            severity="error",
            blocking=True,
            message=f"文件读取失败: {exc}",
        )
        return PhysicalIntegrityResult(
            spec_key=spec_key,
            file_path=path_str,
            ok=False,
            width=None,
            height=None,
            file_size_bytes=0,
            sha256="",
            observations=(obs,),
            error=obs.message,
        )

    if file_size == 0:
        obs = PixelObservation(
            spec_key=spec_key,
            check_id="image_decodable",
            passed=False,
            severity="error",
            blocking=True,
            metric_value=0.0,
            threshold=">0",
            message="图像文件为空（0 字节）",
        )
        return PhysicalIntegrityResult(
            spec_key=spec_key,
            file_path=path_str,
            ok=False,
            width=None,
            height=None,
            file_size_bytes=0,
            sha256=sha,
            observations=(obs,),
            error=obs.message,
        )

    try:
        with Image.open(path) as img_verify:
            img_verify.verify()
        with Image.open(path) as img_load:
            img_load.load()
            actual_w, actual_h = img_load.size
            rgb = img_load.convert("RGB")
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        obs = PixelObservation(
            spec_key=spec_key,
            check_id="image_decodable",
            passed=False,
            severity="error",
            blocking=True,
            message=f"图像损坏或无法解码: {exc}",
        )
        return PhysicalIntegrityResult(
            spec_key=spec_key,
            file_path=path_str,
            ok=False,
            width=None,
            height=None,
            file_size_bytes=file_size,
            sha256=sha,
            observations=(obs,),
            error=obs.message,
        )

    observations: list[PixelObservation] = []
    size_ok = (actual_w, actual_h) == (expected_w, expected_h)
    observations.append(
        PixelObservation(
            spec_key=spec_key,
            check_id="exact_dimensions",
            passed=size_ok,
            severity="info" if size_ok else "error",
            blocking=not size_ok,
            metric_value=float(actual_w * actual_h),
            threshold=f"{expected_w}x{expected_h}",
            message=(
                f"尺寸校验通过: {actual_w}x{actual_h}"
                if size_ok
                else f"尺寸不匹配: 实际 {actual_w}x{actual_h}，期望 {expected_w}x{expected_h}"
            ),
        )
    )

    if include_non_blocking_hints:
        observations.extend(
            _non_blocking_pixel_observations(
                rgb,
                spec_key=spec_key,
                file_size_bytes=file_size,
                soft_max_bytes=soft_max_bytes,
                soft_min_bytes=soft_min_bytes,
            )
        )

    return PhysicalIntegrityResult(
        spec_key=spec_key,
        file_path=path_str,
        ok=size_ok,
        width=actual_w,
        height=actual_h,
        file_size_bytes=file_size,
        sha256=sha,
        observations=tuple(observations),
        error="" if size_ok else f"尺寸不匹配: {actual_w}x{actual_h} != {expected_w}x{expected_h}",
    )


def inspect_delivered_set(
    spec_paths: Mapping[str, str | Path],
    *,
    expected_sizes: Mapping[str, tuple[int, int]] | None = None,
    cta_presets: CtaPresetsConfig | None = None,
    soft_max_bytes: int = 1_500_000,
    soft_min_bytes: int = 10_000,
) -> DeliveredSetInspection:
    """检查一整套交付物料（缺失规范规格也会触发物理硬阻断）。"""
    targets = resolve_expected_sizes(expected_sizes=expected_sizes, cta_presets=cta_presets)
    ordered_keys = list(targets.keys())
    for extra_key in spec_paths:
        if extra_key not in ordered_keys:
            ordered_keys.append(extra_key)

    assets: dict[str, PhysicalIntegrityResult] = {}
    all_obs: list[PixelObservation] = []
    physical_ok = True

    for spec_key in ordered_keys:
        if spec_key not in spec_paths:
            obs = PixelObservation(
                spec_key=spec_key,
                check_id="file_exists",
                passed=False,
                severity="error",
                blocking=True,
                message=f"缺少必要规格文件: {spec_key}",
            )
            res = PhysicalIntegrityResult(
                spec_key=spec_key,
                file_path="",
                ok=False,
                width=None,
                height=None,
                file_size_bytes=0,
                sha256="",
                observations=(obs,),
                error=obs.message,
            )
            assets[spec_key] = res
            all_obs.append(obs)
            physical_ok = False
            continue

        target_size = targets.get(spec_key)
        if target_size is None:
            # 未知额外规格仅记录非阻塞信息，避免意外崩溃
            continue

        res = verify_physical_integrity(
            spec_paths[spec_key],
            target_size,
            spec_key=spec_key,
            soft_max_bytes=soft_max_bytes,
            soft_min_bytes=soft_min_bytes,
        )
        assets[spec_key] = res
        all_obs.extend(res.observations)
        if not res.ok:
            physical_ok = False

    return DeliveredSetInspection(
        physical_ok=physical_ok,
        assets=assets,
        observations=tuple(all_obs),
    )


def detect_batch_similarity_clusters(
    items: Mapping[str, str | Path] | Sequence[tuple[str, str | Path]],
    *,
    max_phash_distance: int = 6,
    min_hist_similarity: float = 0.94,
    spec_key: str = "exact_625",
) -> tuple[list[SimilarityCluster], list[PixelObservation]]:
    """使用 pHash 与 RGB 直方图检测批次主图（默认 625）的相似/克隆簇。

    所有聚类告警均为非阻塞观察（``blocking=False``，符合 D8）。
    """
    pairs: list[tuple[str, Path]] = []
    if isinstance(items, Mapping):
        pairs = [(str(k), Path(v)) for k, v in items.items()]
    else:
        pairs = [(str(k), Path(v)) for k, v in items]

    features: list[tuple[str, str, str, np.ndarray]] = []
    for item_id, path in pairs:
        if not path.exists() or not path.is_file():
            continue
        try:
            rgb = _open_rgb_image(path)
            ph = compute_phash(rgb)
            hist = compute_color_histogram(rgb)
        except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
            continue
        features.append((item_id, str(path), ph, hist))

    n = len(features)
    if n < 2:
        return [], []

    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    edge_info: list[tuple[int, int, int, float, bool, bool]] = []
    for i in range(n):
        for j in range(i + 1, n):
            dist = phash_distance(features[i][2], features[j][2])
            sim = histogram_similarity(features[i][3], features[j][3])
            hit_phash = dist <= max_phash_distance
            hit_hist = sim >= min_hist_similarity
            if hit_phash or hit_hist:
                _union(i, j)
                edge_info.append((i, j, dist, sim, hit_phash, hit_hist))

    groups: dict[int, list[int]] = {}
    for idx in range(n):
        groups.setdefault(_find(idx), []).append(idx)

    clusters: list[SimilarityCluster] = []
    observations: list[PixelObservation] = []
    cluster_no = 0
    for idxs in sorted(groups.values(), key=lambda g: g[0]):
        if len(idxs) < 2:
            continue
        cluster_no += 1
        idx_set = set(idxs)
        relevant = [e for e in edge_info if e[0] in idx_set and e[1] in idx_set]
        min_dist = min(e[2] for e in relevant)
        max_sim = max(e[3] for e in relevant)
        has_phash = any(e[4] for e in relevant)
        has_hist = any(e[5] for e in relevant)
        if has_phash and has_hist:
            reason = "phash+histogram"
        elif has_phash:
            reason = "phash"
        else:
            reason = "histogram"

        member_ids = tuple(features[i][0] for i in idxs)
        member_paths = {features[i][0]: features[i][1] for i in idxs}
        cid = f"cluster-{cluster_no:02d}"
        clusters.append(
            SimilarityCluster(
                cluster_id=cid,
                spec_key=spec_key,
                member_ids=member_ids,
                min_phash_distance=min_dist,
                max_hist_similarity=round(max_sim, 4),
                reason=reason,
                member_paths=member_paths,
            )
        )
        observations.append(
            PixelObservation(
                spec_key=spec_key,
                check_id="batch_similarity_cluster",
                passed=False,
                severity="warn",
                blocking=False,
                metric_value=float(min_dist),
                threshold=f"phash>{max_phash_distance},hist<{min_hist_similarity}",
                message=(
                    f"检测到相似主图簇 {cid} ({reason}): {', '.join(member_ids)} "
                    f"(最小 pHash 距离={min_dist}, 最大直方图相似度={max_sim:.3f}，非阻塞)"
                ),
            )
        )

    return clusters, observations


def build_finalized_set_result(
    *,
    intent_id: str,
    batch_id: str,
    provider_id: str,
    inspection: DeliveredSetInspection,
    extra_observations: Sequence[PixelObservation] = (),
) -> FinalizedSetResult:
    """将检查结果组装为不可变的 ``FinalizedSetResult`` 契约对象。"""
    assets: list[FinalizedAsset] = []
    for spec_key in sorted(inspection.assets.keys()):
        res = inspection.assets[spec_key]
        if res.width is None or res.height is None or res.width < 1 or res.height < 1:
            continue
        asset_id = f"{batch_id}:{intent_id}:{provider_id}:{spec_key}"
        assets.append(
            FinalizedAsset(
                asset_id=asset_id,
                intent_id=intent_id,
                batch_id=batch_id,
                spec_key=spec_key,
                provider_id=provider_id,
                file_path=res.file_path,
                width=res.width,
                height=res.height,
                file_size_bytes=res.file_size_bytes,
                sha256=res.sha256,
                observations=res.observations,
            )
        )

    merged_obs = tuple(inspection.observations) + tuple(extra_observations)
    blocking_ok = inspection.physical_ok and not any(o.blocking and not o.passed for o in extra_observations)
    return FinalizedSetResult(
        intent_id=intent_id,
        batch_id=batch_id,
        provider_id=provider_id,
        assets=tuple(assets),
        observations=merged_obs,
        all_blocking_ok=blocking_ok,
    )
