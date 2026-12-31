"""Codex Native 物理交付完整性校验器（Layer 3，洁净实现）。

校验原则（对齐 D8）：
- 阻塞项（``blocking=True``）仅限**物理交付完整性**：
  1. 4 个规格文件齐全且为可读单帧 PNG；
  2. 窄图原生源图 ``rawAspectRatio >= 2.85``（防止窄图退化为 16:9 / 3:2）；
  3. 交付尺寸精确匹配 ``970×625`` / ``975×500`` / ``970×265`` / ``970×160``；
  4. 无重复路径与重复 SHA-256 内容，且与 manifest 声明一致；
- 所有审美、视觉预算与体积软提示均强制设置为 ``blocking=False``。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
from typing import Any

from PIL import Image

from pushlab2.core.contracts import PixelObservation

EXACT4_TARGET_SIZES: dict[str, tuple[int, int]] = {
    "exact_625": (970, 625),
    "exact_500": (975, 500),
    "exact_265": (970, 265),
    "exact_160": (970, 160),
}
NARROW_SPEC_KEYS: frozenset[str] = frozenset({"exact_265", "exact_160"})
MIN_NARROW_RAW_ASPECT_RATIO = 2.85
SOFT_BYTE_BUDGETS: dict[str, int] = {
    "exact_160": 500 * 1024,
    "exact_265": 500 * 1024,
    "exact_500": 700 * 1024,
    "exact_625": 700 * 1024,
}


@dataclass
class CodexVerificationReport:
    """单套 4 图物理完整性与非阻塞观察报告。"""

    passed: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    observations: list[PixelObservation] = field(default_factory=list)
    per_spec: dict[str, dict[str, Any]] = field(default_factory=dict)
    raw_sha256: dict[str, str] = field(default_factory=dict)
    delivered_sha256: dict[str, str] = field(default_factory=dict)

    @property
    def blocking_observations(self) -> tuple[PixelObservation, ...]:
        return tuple(obs for obs in self.observations if obs.blocking and not obs.passed)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inspect_png(path: Path) -> tuple[bool, tuple[int, int] | None, str]:
    try:
        with Image.open(path) as img:
            if str(img.format or "").upper() != "PNG":
                return False, tuple(img.size), f"文件格式非 PNG: {img.format}"
            frames = int(getattr(img, "n_frames", 1) or 1)
            if frames != 1:
                return False, tuple(img.size), f"PNG 帧数异常: {frames}"
            img.verify()
        with Image.open(path) as img:
            img.load()
            size = (int(img.size[0]), int(img.size[1]))
        return True, size, ""
    except Exception as exc:
        return False, None, f"PNG 无法读取或已损坏: {exc}"


def _coerce_aesthetic_observations(
    spec_key: str,
    raw_items: Sequence[PixelObservation | Mapping[str, Any]],
) -> list[PixelObservation]:
    """D8：所有审美观察一律强制为 ``blocking=False``。"""
    coerced: list[PixelObservation] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, PixelObservation):
            coerced.append(
                item.model_copy(
                    update={
                        "blocking": False,
                        "severity": "warn" if not item.passed and item.severity == "error" else item.severity,
                    }
                )
            )
        elif isinstance(item, Mapping):
            passed = bool(item.get("passed", True))
            severity = str(item.get("severity", "info" if passed else "warn"))
            if severity == "error":
                severity = "warn"
            if severity not in {"info", "warn", "error"}:
                severity = "warn"
            coerced.append(
                PixelObservation(
                    spec_key=spec_key,
                    check_id=str(item.get("check_id", f"aesthetic_{idx}")),
                    passed=passed,
                    severity=severity,  # type: ignore[arg-type]
                    blocking=False,
                    metric_value=item.get("metric_value"),
                    threshold=str(item.get("threshold", "")),
                    message=str(item.get("message", "")),
                )
            )
    return coerced


def verify_codex_delivery(
    *,
    raw_sources: Mapping[str, str | os.PathLike[str]],
    delivered_files: Mapping[str, str | os.PathLike[str]],
    expected_sizes: Mapping[str, tuple[int, int]] | None = None,
    min_narrow_raw_aspect_ratio: float = MIN_NARROW_RAW_ASPECT_RATIO,
    declared_raw_sha256: Mapping[str, str] | None = None,
    declared_delivered_sha256: Mapping[str, str] | None = None,
    safe_band_covered: Mapping[str, bool] | None = None,
    aesthetic_inspector: Callable[[str, Path], Sequence[PixelObservation | Mapping[str, Any]]] | None = None,
) -> CodexVerificationReport:
    """执行 4 图物理交付完整性校验与非阻塞审美观察。"""
    if float(min_narrow_raw_aspect_ratio) <= 0:
        raise ValueError("min_narrow_raw_aspect_ratio 必须为正数")

    targets = dict(expected_sizes or EXACT4_TARGET_SIZES)
    errors: list[str] = []
    warnings: list[str] = []
    observations: list[PixelObservation] = []
    per_spec: dict[str, dict[str, Any]] = {}
    raw_hashes: dict[str, str] = {}
    del_hashes: dict[str, str] = {}

    if set(delivered_files.keys()) != set(targets.keys()):
        missing = sorted(set(targets.keys()) - set(delivered_files.keys()))
        extra = sorted(set(delivered_files.keys()) - set(targets.keys()))
        msg = f"交付规格集合不完整: missing={missing}, extra={extra}"
        errors.append(msg)
        observations.append(
            PixelObservation(
                spec_key="*",
                check_id="physical_slot_coverage",
                passed=False,
                severity="error",
                blocking=True,
                metric_value=float(len(delivered_files)),
                threshold=f"=={len(targets)}",
                message=msg,
            )
        )

    seen_delivered_paths: dict[str, str] = {}
    seen_delivered_hashes: dict[str, str] = {}
    seen_raw_hashes: dict[str, str] = {}

    for spec_key, target_size in targets.items():
        spec_errors: list[str] = []
        raw_entry = raw_sources.get(spec_key)
        del_entry = delivered_files.get(spec_key)
        raw_path = Path(raw_entry).expanduser().resolve() if raw_entry else None
        del_path = Path(del_entry).expanduser().resolve() if del_entry else None
        is_narrow = spec_key in NARROW_SPEC_KEYS or target_size in {(970, 160), (970, 265)}

        detail: dict[str, Any] = {
            "spec_key": spec_key,
            "target_size": list(target_size),
            "raw_path": str(raw_path) if raw_path else None,
            "delivered_path": str(del_path) if del_path else None,
            "raw_size": None,
            "raw_aspect_ratio": None,
            "delivered_size": None,
            "byte_size": None,
            "errors": spec_errors,
        }

        # 1) 原生源图校验 + 窄图 rawAspectRatio >= 2.85 防退化检查
        if raw_path is None or not raw_path.is_file():
            msg = f"{spec_key}: 缺失原生源图"
            spec_errors.append(msg)
            observations.append(
                PixelObservation(
                    spec_key=spec_key,
                    check_id="physical_raw_readable",
                    passed=False,
                    severity="error",
                    blocking=True,
                    message=msg,
                )
            )
        else:
            raw_ok, raw_size, raw_err = _inspect_png(raw_path)
            if not raw_ok or raw_size is None:
                msg = f"{spec_key}: 原生源图不可读 ({raw_err})"
                spec_errors.append(msg)
                observations.append(
                    PixelObservation(
                        spec_key=spec_key,
                        check_id="physical_raw_readable",
                        passed=False,
                        severity="error",
                        blocking=True,
                        message=msg,
                    )
                )
            else:
                detail["raw_size"] = list(raw_size)
                ratio = float(raw_size[0]) / float(raw_size[1]) if raw_size[1] > 0 else 0.0
                detail["raw_aspect_ratio"] = round(ratio, 4)
                raw_digest = _sha256_file(raw_path)
                raw_hashes[spec_key] = raw_digest
                if declared_raw_sha256 and spec_key in declared_raw_sha256:
                    if raw_digest.lower() != declared_raw_sha256[spec_key].strip().lower():
                        msg = f"{spec_key}: 原生源图 SHA-256 与声明不一致"
                        spec_errors.append(msg)
                        observations.append(
                            PixelObservation(
                                spec_key=spec_key,
                                check_id="physical_raw_sha256",
                                passed=False,
                                severity="error",
                                blocking=True,
                                message=msg,
                            )
                        )
                if raw_digest in seen_raw_hashes:
                    msg = f"{spec_key}: 与 {seen_raw_hashes[raw_digest]} 共享相同原生源图内容"
                    spec_errors.append(msg)
                    observations.append(
                        PixelObservation(
                            spec_key=spec_key,
                            check_id="physical_raw_unique",
                            passed=False,
                            severity="error",
                            blocking=True,
                            message=msg,
                        )
                    )
                else:
                    seen_raw_hashes[raw_digest] = spec_key

                if is_narrow:
                    ratio_ok = ratio >= float(min_narrow_raw_aspect_ratio)
                    observations.append(
                        PixelObservation(
                            spec_key=spec_key,
                            check_id="physical_narrow_raw_aspect_ratio",
                            passed=ratio_ok,
                            severity="info" if ratio_ok else "error",
                            blocking=not ratio_ok,
                            metric_value=round(ratio, 4),
                            threshold=f">={min_narrow_raw_aspect_ratio:.2f}",
                            message=(
                                "窄图原生比例符合 3:1 安全带要求"
                                if ratio_ok
                                else f"{spec_key}: 窄图原生宽高比退化 {ratio:.4f} < {min_narrow_raw_aspect_ratio:.2f}"
                            ),
                        )
                    )
                    if not ratio_ok:
                        spec_errors.append(
                            f"{spec_key}: rawAspectRatio 过低 ({ratio:.4f} < {min_narrow_raw_aspect_ratio:.2f})"
                        )

        if is_narrow and safe_band_covered is not None and safe_band_covered.get(spec_key) is False:
            msg = f"{spec_key}: 安全带未完整覆盖（safe_band_covered=False）"
            spec_errors.append(msg)
            observations.append(
                PixelObservation(
                    spec_key=spec_key,
                    check_id="physical_safe_band_coverage",
                    passed=False,
                    severity="error",
                    blocking=True,
                    message=msg,
                )
            )

        # 2) 交付图可读性、精确尺寸与唯一性校验
        if del_path is None or not del_path.is_file():
            msg = f"{spec_key}: 缺失交付文件"
            spec_errors.append(msg)
            observations.append(
                PixelObservation(
                    spec_key=spec_key,
                    check_id="physical_delivered_readable",
                    passed=False,
                    severity="error",
                    blocking=True,
                    message=msg,
                )
            )
        else:
            norm_path = os.path.normcase(str(del_path))
            if norm_path in seen_delivered_paths:
                msg = f"{spec_key}: 与 {seen_delivered_paths[norm_path]} 指向同一交付路径"
                spec_errors.append(msg)
                observations.append(
                    PixelObservation(
                        spec_key=spec_key,
                        check_id="physical_delivered_unique_path",
                        passed=False,
                        severity="error",
                        blocking=True,
                        message=msg,
                    )
                )
            else:
                seen_delivered_paths[norm_path] = spec_key

            del_ok, del_size, del_err = _inspect_png(del_path)
            if not del_ok or del_size is None:
                msg = f"{spec_key}: 交付 PNG 不可读 ({del_err})"
                spec_errors.append(msg)
                observations.append(
                    PixelObservation(
                        spec_key=spec_key,
                        check_id="physical_delivered_readable",
                        passed=False,
                        severity="error",
                        blocking=True,
                        message=msg,
                    )
                )
            else:
                detail["delivered_size"] = list(del_size)
                size_ok = del_size == tuple(target_size)
                observations.append(
                    PixelObservation(
                        spec_key=spec_key,
                        check_id="physical_exact_dimensions",
                        passed=size_ok,
                        severity="info" if size_ok else "error",
                        blocking=not size_ok,
                        threshold=f"{target_size[0]}x{target_size[1]}",
                        message=(
                            f"交付尺寸精确匹配 {target_size[0]}x{target_size[1]}"
                            if size_ok
                            else f"{spec_key}: 交付尺寸 {del_size[0]}x{del_size[1]} != 预期 {target_size[0]}x{target_size[1]}"
                        ),
                    )
                )
                if not size_ok:
                    spec_errors.append(
                        f"{spec_key}: 交付尺寸不符 ({del_size[0]}x{del_size[1]} != {target_size[0]}x{target_size[1]})"
                    )

                byte_size = int(del_path.stat().st_size)
                detail["byte_size"] = byte_size
                budget = SOFT_BYTE_BUDGETS.get(spec_key)
                if budget is not None:
                    within_budget = byte_size <= budget
                    if not within_budget:
                        warnings.append(f"{spec_key}: 文件体积 {byte_size}B 超出软预算 {budget}B")
                    observations.append(
                        PixelObservation(
                            spec_key=spec_key,
                            check_id="byte_budget_soft",
                            passed=within_budget,
                            severity="info" if within_budget else "warn",
                            blocking=False,
                            metric_value=float(byte_size),
                            threshold=f"<={budget}",
                            message="文件体积在软预算内" if within_budget else f"文件体积超出软预算 ({byte_size} > {budget})",
                        )
                    )

                del_digest = _sha256_file(del_path)
                del_hashes[spec_key] = del_digest
                if declared_delivered_sha256 and spec_key in declared_delivered_sha256:
                    if del_digest.lower() != declared_delivered_sha256[spec_key].strip().lower():
                        msg = f"{spec_key}: 交付图 SHA-256 与声明不一致"
                        spec_errors.append(msg)
                        observations.append(
                            PixelObservation(
                                spec_key=spec_key,
                                check_id="physical_delivered_sha256",
                                passed=False,
                                severity="error",
                                blocking=True,
                                message=msg,
                            )
                        )
                if del_digest in seen_delivered_hashes:
                    msg = f"{spec_key}: 与 {seen_delivered_hashes[del_digest]} 交付内容哈希重复"
                    spec_errors.append(msg)
                    observations.append(
                        PixelObservation(
                            spec_key=spec_key,
                            check_id="physical_delivered_unique_hash",
                            passed=False,
                            severity="error",
                            blocking=True,
                            message=msg,
                        )
                    )
                else:
                    seen_delivered_hashes[del_digest] = spec_key

                # 3) 可选审美观察（D8：恒非阻塞 blocking=False）
                if aesthetic_inspector is not None:
                    try:
                        extra = _coerce_aesthetic_observations(spec_key, aesthetic_inspector(spec_key, del_path))
                        observations.extend(extra)
                        for obs in extra:
                            if not obs.passed:
                                warnings.append(f"{spec_key} [non-blocking] {obs.check_id}: {obs.message}")
                    except Exception as exc:
                        warnings.append(f"{spec_key} 审美检查异常（已忽略，非阻塞）: {exc}")

        errors.extend(spec_errors)
        per_spec[spec_key] = detail

    dedup_errors = list(dict.fromkeys(errors))
    dedup_warnings = list(dict.fromkeys(warnings))
    return CodexVerificationReport(
        passed=not dedup_errors,
        errors=dedup_errors,
        warnings=dedup_warnings,
        observations=observations,
        per_spec=per_spec,
        raw_sha256=raw_hashes,
        delivered_sha256=del_hashes,
    )


__all__ = [
    "EXACT4_TARGET_SIZES",
    "MIN_NARROW_RAW_ASPECT_RATIO",
    "NARROW_SPEC_KEYS",
    "SOFT_BYTE_BUDGETS",
    "CodexVerificationReport",
    "verify_codex_delivery",
]
