"""Nano Banana 3 (grsai) 供应商插件。

设计要点：
- 通过 ``openai_images`` 兼容 HTTP 协议 + Vault 凭据调用（``base_url`` 与 ``api_key``
  严格从 Vault/环境变量读取，不在代码中硬编码密钥或地址）；
- 提供 ``probe_custom_dimensions(sizes=("2910x480", "1940x1250"), ...)`` 实测接口返回的
  实际像素宽高与偏差百分比，并返回推荐的 ``geometry_mode``（偏差 ``<= 2.5%`` 推荐
  ``exact_ratio``，否则 ``safe_band_extract``）；
- 根据 ``config/providers.yaml`` 中 ``geometry_mode`` 自动路由渲染、执行与收口逻辑
  （``exact_ratio`` | ``safe_band_extract`` | ``probe_pending``）。
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from pathlib import Path
import time
from typing import Any

from PIL import Image

from pushlab2.core.contracts import (
    CanvasCapabilities,
    CategorySpec,
    CreativeIntent,
    CtaPresetsConfig,
    FinalizedAsset,
    FinalizedSetResult,
    GeometryMode,
    PixelObservation,
    ProviderConfigSpec,
    ProviderHealthReport,
    RawGenerationResult,
    ReferencePoolSnapshot,
    RenderedPromptSet,
    RenderedPromptSpec,
    StyleSpec,
    sha256_hex,
)
from pushlab2.core.errors import PushLabV2Error, UncertainDispatchError, ValidationBlockedError
from pushlab2.core.http_client import HttpClient
from pushlab2.core.vault import RedactedSecret, Vault, redact_text
from pushlab2.providers.base import (
    MASTER_SPEC_KEY,
    TARGET_SIZES,
    atomic_write_bytes,
    compute_bytes_sha256,
    get_master_reference_paths,
    make_asset_id,
    resolve_provider_secret,
)
from pushlab2.providers.geometry.exact_ratio import (
    ASPECT_DRIFT_LIMIT_PCT,
    compute_aspect_drift_pct,
    finalize_exact_ratio,
)
from pushlab2.providers.geometry.safe_band import extract_safe_band
from pushlab2.providers.prompt_specs import render_nano_banana_prompt_set

DEFAULT_NANO_BANANA_MODEL = "nano-banana-3-grsai"
DEFAULT_PROBE_SIZES: tuple[str, ...] = ("2910x480", "1940x1250")


def _parse_size_str(size_str: str) -> tuple[int, int]:
    parts = size_str.strip().lower().split("x")
    if len(parts) != 2:
        raise ValidationBlockedError(f"尺寸字符串格式无效（应为 WxH）: {size_str}")
    try:
        w, h = int(parts[0]), int(parts[1])
    except ValueError:
        raise ValidationBlockedError(f"尺寸字符串包含非整数值: {size_str}") from None
    if w <= 0 or h <= 0:
        raise ValidationBlockedError(f"尺寸必须为正整数: {size_str}")
    return w, h


MAX_MASTER_REFS = 2
MAX_REF_LONG_EDGE = 1024


def _encode_file_data_uri(path: Path, *, max_long_edge: int = MAX_REF_LONG_EDGE) -> str:
    """将参考图按长边 <= max_long_edge 等比压缩为紧凑 JPEG data URI，避免大 base64 导致网关超时。"""
    raw = path.read_bytes()
    try:
        with Image.open(BytesIO(raw)) as img:
            if img.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                converted = img.convert("RGBA")
                bg.paste(converted, mask=converted.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            w, h = img.size
            longest = max(w, h)
            if longest > max_long_edge:
                scale = max_long_edge / float(longest)
                img = img.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=85, optimize=True)
            return f"data:image/jpeg;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"
    except Exception:
        suffix = path.suffix.lower()
        mime = "image/jpeg" if suffix in {".jpg", ".jpeg"} else ("image/webp" if suffix == ".webp" else "image/png")
        return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


def _read_image_size(data: bytes) -> tuple[int, int]:
    with Image.open(BytesIO(data)) as img:
        return img.size


def _extract_image_bytes(payload: dict[str, Any], http_client: HttpClient, api_key: RedactedSecret) -> tuple[bytes, str]:
    request_id = str(payload.get("id") or payload.get("request_id") or "")
    data_list = payload.get("data")
    if not isinstance(data_list, list) or not data_list:
        raise PushLabV2Error("Nano Banana 3 响应缺少 data 列表", error_code="provider_bad_response")
    first = data_list[0]
    if not isinstance(first, dict):
        raise PushLabV2Error("Nano Banana 3 响应 data[0] 格式无效", error_code="provider_bad_response")

    b64_data = first.get("b64_json")
    if isinstance(b64_data, str) and b64_data.strip():
        return base64.b64decode(b64_data.strip()), request_id

    image_url = first.get("url")
    if isinstance(image_url, str) and image_url.strip():
        resp = http_client.get(image_url.strip(), max_retries=0, extra_secrets=(api_key,))
        if resp.status_code != 200:
            raise PushLabV2Error(
                f"Nano Banana 3 图像下载失败: HTTP {resp.status_code}",
                error_code="provider_download_failed",
            )
        return resp.content, request_id

    raise PushLabV2Error("Nano Banana 3 响应既无 b64_json 也无 url", error_code="provider_bad_response")


class NanoBanana3Plugin:
    """Nano Banana 3 可探测、双几何模式动态路由插件。"""

    def __init__(
        self,
        config: ProviderConfigSpec,
        *,
        http_client: HttpClient | None = None,
        vault: Vault | None = None,
        base_url: str | None = None,
    ) -> None:
        self.config = config
        self.provider_id = config.provider_id
        self._http_client = http_client if http_client is not None else HttpClient(timeout_seconds=config.timeout_seconds)
        self._vault = vault
        self._base_url_override = base_url.rstrip("/") if base_url else None

    @property
    def geometry_mode(self) -> GeometryMode:
        return self.config.geometry_mode

    def _active_render_sizes(self) -> dict[str, tuple[int, int]]:
        if self.geometry_mode == "safe_band_extract" and self.config.fallback_safe_band_sizes:
            return dict(self.config.fallback_safe_band_sizes)
        if self.geometry_mode == "probe_pending" and self.config.fallback_safe_band_sizes:
            return dict(self.config.fallback_safe_band_sizes)
        return dict(self.config.supported_sizes)

    def capabilities(self) -> CanvasCapabilities:
        return CanvasCapabilities(
            provider_id=self.provider_id,
            geometry_mode=self.geometry_mode,
            supported_sizes=self._active_render_sizes(),
            supports_custom_dimensions=self.config.supports_custom_dimensions,
            supports_master_reference=self.config.supports_master_reference,
            max_calls_per_set=self.config.max_calls_per_set,
        )

    def _resolve_credentials(self, vault: Vault | None) -> tuple[str | None, RedactedSecret | None]:
        active_vault = vault if vault is not None else self._vault
        base_url = self._base_url_override or resolve_provider_secret(
            self.config, vault=active_vault, kind="base_url"
        )
        api_key = resolve_provider_secret(self.config, vault=active_vault, kind="api_key")
        return (str(base_url).rstrip("/") if base_url else None), (
            api_key if isinstance(api_key, RedactedSecret) else None
        )

    def health_check(self, *, vault: Vault | None = None) -> ProviderHealthReport:
        base_url, api_key = self._resolve_credentials(vault)
        if not base_url or api_key is None or api_key.is_empty():
            return ProviderHealthReport(
                provider_id=self.provider_id,
                healthy=False,
                configured=False,
                status="missing_credentials",
                message="缺少 base_url 或 api_key 凭据（请通过 Vault 或环境变量配置）",
            )
        if self.geometry_mode == "probe_pending":
            return ProviderHealthReport(
                provider_id=self.provider_id,
                healthy=False,
                configured=True,
                status="probe_pending",
                message="Nano Banana 3 尚待执行 probe_custom_dimensions 实测自定义尺寸支持情况",
            )
        return ProviderHealthReport(
            provider_id=self.provider_id,
            healthy=True,
            configured=True,
            status="ok",
            message=f"Nano Banana 3 配置就绪（geometry_mode={self.geometry_mode}）",
        )

    def probe_custom_dimensions(
        self,
        sizes: Sequence[str] = DEFAULT_PROBE_SIZES,
        *,
        vault: Vault | None = None,
        ledger: Any = None,
        prompt: str = "Clean minimalist geometric color gradient banner with zero text.",
        run_id: str = "probe_nano_banana_3",
        intent_id: str = "probe_custom_dimensions",
    ) -> dict[str, Any]:
        """探测目标服务端对自定义像素尺寸的实际支持情况并返回推荐 ``geometry_mode``。"""
        base_url, api_key = self._resolve_credentials(vault)
        if not base_url or api_key is None or api_key.is_empty():
            raise ValidationBlockedError("probe_custom_dimensions 缺少 base_url 或 api_key 凭据")

        endpoint = f"{base_url}/images/generations"
        headers = {
            "Authorization": RedactedSecret(f"Bearer {api_key.reveal()}"),
            "Content-Type": "application/json",
        }
        model_name = self.config.model_name or DEFAULT_NANO_BANANA_MODEL

        results: list[dict[str, Any]] = []
        all_within_limit = True

        for size_str in sizes:
            req_w, req_h = _parse_size_str(size_str)
            spec_key = f"probe_{req_w}x{req_h}"
            body = {
                "model": model_name,
                "prompt": prompt,
                "size": f"{req_w}x{req_h}",
                "n": 1,
                "response_format": "b64_json",
            }
            ledger_id: int | None = None
            if ledger is not None:
                ledger_id = ledger.reserve(
                    run_id=run_id,
                    intent_id=intent_id,
                    spec_key=spec_key,
                    provider_id=self.provider_id,
                    request_fingerprint=sha256_hex(f"probe:{model_name}:{req_w}x{req_h}:{prompt}"),
                )

            try:
                if ledger is not None and ledger_id is not None:
                    ledger.mark_submitted(ledger_id)
                resp = self._http_client.post_once(
                    endpoint,
                    headers=headers,
                    json_body=body,
                    timeout_seconds=self.config.timeout_seconds,
                    extra_secrets=(api_key,),
                )
            except UncertainDispatchError as exc:
                if ledger is not None and ledger_id is not None:
                    ledger.mark_unknown(ledger_id, error_message=str(exc))
                raise
            except Exception as exc:
                if ledger is not None and ledger_id is not None:
                    ledger.mark_failed(ledger_id, error_message=str(exc))
                raise

            if resp.status_code != 200:
                snippet = redact_text((resp.text or "").replace("\r", " ").replace("\n", " ").strip()[:220], (api_key,))
                msg = f"Nano Banana 3 探测 HTTP {resp.status_code} ({size_str})" + (f": {snippet}" if snippet else "")
                if ledger is not None and ledger_id is not None:
                    ledger.mark_failed(ledger_id, error_message=msg, http_status=resp.status_code)
                raise PushLabV2Error(
                    msg,
                    error_code="provider_probe_failed",
                    details={"status_code": resp.status_code, "error_snippet": snippet},
                )

            payload = resp.json()
            image_bytes, request_id = _extract_image_bytes(payload, self._http_client, api_key)
            actual_w, actual_h = _read_image_size(image_bytes)
            drift_pct = compute_aspect_drift_pct((actual_w, actual_h), (req_w, req_h))
            exact_ok = drift_pct <= ASPECT_DRIFT_LIMIT_PCT
            if not exact_ok:
                all_within_limit = False

            if ledger is not None and ledger_id is not None:
                ledger.mark_succeeded(ledger_id, remote_request_id=request_id, http_status=resp.status_code)

            results.append(
                {
                    "requested_size": [req_w, req_h],
                    "actual_size": [actual_w, actual_h],
                    "aspect_drift_pct": round(drift_pct, 4),
                    "within_exact_limit": exact_ok,
                    "request_id": request_id,
                }
            )

        recommended: GeometryMode = "exact_ratio" if all_within_limit else "safe_band_extract"
        return {
            "provider_id": self.provider_id,
            "model_name": model_name,
            "drift_limit_pct": ASPECT_DRIFT_LIMIT_PCT,
            "results": results,
            "recommended_geometry_mode": recommended,
        }

    def render_prompts(
        self,
        intent: CreativeIntent,
        snapshot: ReferencePoolSnapshot,
        *,
        category: CategorySpec | Any = None,
        style_spec: StyleSpec | None = None,
        cta_presets: CtaPresetsConfig | None = None,
    ) -> RenderedPromptSet:
        effective_mode: GeometryMode = (
            "safe_band_extract" if self.geometry_mode == "probe_pending" else self.geometry_mode
        )
        prompt_set, report = render_nano_banana_prompt_set(
            intent,
            snapshot,
            category=category,
            target_sizes=TARGET_SIZES,
            render_sizes=self._active_render_sizes(),
            geometry_mode=effective_mode,
            style_spec=style_spec,
            cta_presets=cta_presets,
            provider_id=self.provider_id,
        )
        if not report.passed:
            raise ValidationBlockedError(
                f"Nano Banana 3 提示词规范校验阻断: {'; '.join(report.blocking_issues)}",
                details={"intent_id": intent.intent_id, "issues": list(report.blocking_issues)},
            )
        return prompt_set

    def _dispatch_one(
        self,
        spec: RenderedPromptSpec,
        *,
        run_id: str,
        intent_id: str,
        output_dir: Path,
        ledger: Any,
        base_url: str,
        api_key: RedactedSecret,
        ref_paths: Sequence[Path],
    ) -> RawGenerationResult:
        req_w, req_h = spec.slot.render_size
        size_str = f"{req_w}x{req_h}"
        body: dict[str, Any] = {
            "model": self.config.model_name or DEFAULT_NANO_BANANA_MODEL,
            "prompt": spec.prompt_text,
            "size": size_str,
            "n": 1,
            "response_format": "b64_json",
        }
        if ref_paths:
            body["reference_images"] = [_encode_file_data_uri(p) for p in ref_paths]

        req_fp = sha256_hex(f"{self.provider_id}:{spec.spec_key}:{size_str}:{spec.prompt_text}")
        ledger_id = ledger.reserve(
            run_id=run_id,
            intent_id=intent_id,
            spec_key=spec.spec_key,
            provider_id=self.provider_id,
            request_fingerprint=req_fp,
        )

        endpoint = f"{base_url}/images/generations"
        headers = {
            "Authorization": RedactedSecret(f"Bearer {api_key.reveal()}"),
            "Content-Type": "application/json",
        }
        started = time.monotonic()
        try:
            ledger.mark_submitted(ledger_id)
            resp = self._http_client.post_once(
                endpoint,
                headers=headers,
                json_body=body,
                timeout_seconds=self.config.timeout_seconds,
                extra_secrets=(api_key,),
            )
        except UncertainDispatchError as exc:
            ledger.mark_unknown(ledger_id, error_message=str(exc))
            raise
        except Exception as exc:
            ledger.mark_failed(ledger_id, error_message=str(exc))
            raise

        elapsed_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            snippet = redact_text((resp.text or "").replace("\r", " ").replace("\n", " ").strip()[:220], (api_key,))
            msg = f"Nano Banana 3 HTTP {resp.status_code}" + (f": {snippet}" if snippet else "")
            ledger.mark_failed(ledger_id, error_message=msg, http_status=resp.status_code)
            raise PushLabV2Error(
                msg,
                error_code="provider_http_error",
                details={"status_code": resp.status_code, "error_snippet": snippet},
            )

        try:
            payload = resp.json()
            image_bytes, request_id = _extract_image_bytes(payload, self._http_client, api_key)
            actual_w, actual_h = _read_image_size(image_bytes)
        except Exception as exc:
            ledger.mark_failed(ledger_id, error_message=str(exc), http_status=resp.status_code)
            raise

        raw_path = output_dir / "raw" / f"{intent_id}_{spec.spec_key}.png"
        atomic_write_bytes(raw_path, image_bytes)
        ledger.mark_succeeded(ledger_id, remote_request_id=request_id, http_status=resp.status_code)

        return RawGenerationResult(
            run_id=run_id,
            intent_id=intent_id,
            provider_id=self.provider_id,
            spec_key=spec.spec_key,
            local_path=str(raw_path),
            mime_type="image/png",
            width=actual_w,
            height=actual_h,
            sha256=compute_bytes_sha256(image_bytes),
            remote_request_id=request_id,
            elapsed_ms=elapsed_ms,
            metadata={
                "geometry_mode": self.geometry_mode,
                "requested_size": [req_w, req_h],
                "ref_count": len(ref_paths),
            },
        )

    def execute_set(
        self,
        prompt_set: RenderedPromptSet,
        *,
        run_id: str,
        output_dir: Path,
        ledger: Any,
        vault: Vault | None = None,
        master_reference_paths: Sequence[str | Path] = (),
        intent: CreativeIntent | None = None,
        snapshot: ReferencePoolSnapshot | None = None,
        attach_snapshot_refs_on_master: bool = False,
    ) -> list[RawGenerationResult]:
        if self.geometry_mode == "probe_pending":
            raise ValidationBlockedError(
                "Nano Banana 3 当前处于 probe_pending 状态，请先执行 probe_custom_dimensions 并更新 providers.yaml"
            )
        if len(prompt_set.specs) > self.config.max_calls_per_set:
            raise ValidationBlockedError(
                f"Nano Banana 3 单套请求数超过上限: {len(prompt_set.specs)} > {self.config.max_calls_per_set}"
            )
        base_url, api_key = self._resolve_credentials(vault)
        if not base_url or api_key is None or api_key.is_empty():
            raise ValidationBlockedError("Nano Banana 3 缺少 base_url 或 api_key 凭据")

        out_dir = Path(output_dir)
        by_key = {spec.spec_key: spec for spec in prompt_set.specs}
        if MASTER_SPEC_KEY not in by_key:
            raise ValidationBlockedError(f"Nano Banana 3 缺少母图槽位 {MASTER_SPEC_KEY}")

        # 默认首张不附带原始商店截图（避免宣传字/杂乱布局污染）；显式传入 master_reference_paths 仍生效
        ref_sources = (
            (*master_reference_paths, *get_master_reference_paths(snapshot))
            if attach_snapshot_refs_on_master
            else tuple(master_reference_paths)
        )
        initial_refs: list[Path] = []
        for raw_ref in ref_sources:
            candidate = Path(raw_ref)
            if candidate.exists() and candidate.is_file() and candidate not in initial_refs:
                initial_refs.append(candidate)
            if len(initial_refs) >= MAX_MASTER_REFS:
                break

        master_result = self._dispatch_one(
            by_key[MASTER_SPEC_KEY],
            run_id=run_id,
            intent_id=prompt_set.intent_id,
            output_dir=out_dir,
            ledger=ledger,
            base_url=base_url,
            api_key=api_key,
            ref_paths=initial_refs,
        )

        derived_specs = [s for s in prompt_set.specs if s.spec_key != MASTER_SPEC_KEY]
        derived_results: dict[str, RawGenerationResult] = {}
        master_ref_tuple = (Path(master_result.local_path),)
        if derived_specs:
            with ThreadPoolExecutor(max_workers=min(3, len(derived_specs))) as pool:
                future_map = {
                    pool.submit(
                        self._dispatch_one,
                        spec,
                        run_id=run_id,
                        intent_id=prompt_set.intent_id,
                        output_dir=out_dir,
                        ledger=ledger,
                        base_url=base_url,
                        api_key=api_key,
                        ref_paths=master_ref_tuple,
                    ): spec.spec_key
                    for spec in derived_specs
                }
                for future in as_completed(future_map):
                    key = future_map[future]
                    derived_results[key] = future.result()

        ordered: list[RawGenerationResult] = [master_result]
        for spec in derived_specs:
            ordered.append(derived_results[spec.spec_key])
        return ordered

    def finalize_set(
        self,
        raw_results: Sequence[RawGenerationResult],
        *,
        intent: CreativeIntent,
        output_dir: Path,
    ) -> FinalizedSetResult:
        if self.geometry_mode == "probe_pending":
            raise ValidationBlockedError(
                "Nano Banana 3 当前处于 probe_pending 状态，无法确定几何收口模式"
            )
        out_dir = Path(output_dir)
        assets: list[FinalizedAsset] = []
        all_obs: list[PixelObservation] = []

        for raw in raw_results:
            target = TARGET_SIZES[raw.spec_key]
            final_path = out_dir / "final" / f"{intent.intent_id}_{raw.spec_key}.png"
            if self.geometry_mode == "exact_ratio":
                res = finalize_exact_ratio(
                    Path(raw.local_path),
                    target,
                    spec_key=raw.spec_key,
                    output_path=final_path,
                    strict_drift=False,
                )
                observations = res.observations
                file_size_bytes = res.file_size_bytes
                sha = res.sha256
                final_w, final_h = res.target_size
            else:
                res_sb = extract_safe_band(
                    Path(raw.local_path),
                    target,
                    spec_key=raw.spec_key,
                    centering_y=0.48,
                    output_path=final_path,
                )
                observations = res_sb.observations
                file_size_bytes = res_sb.file_size_bytes
                sha = res_sb.sha256
                final_w, final_h = res_sb.target_size

            all_obs.extend(observations)
            assets.append(
                FinalizedAsset(
                    asset_id=make_asset_id(intent.batch_id, intent.intent_id, raw.spec_key),
                    intent_id=intent.intent_id,
                    batch_id=intent.batch_id,
                    spec_key=raw.spec_key,
                    provider_id=self.provider_id,
                    file_path=str(final_path),
                    width=final_w,
                    height=final_h,
                    file_size_bytes=file_size_bytes,
                    sha256=sha,
                    observations=observations,
                )
            )

        all_blocking_ok = all((not obs.blocking) or obs.passed for obs in all_obs)
        return FinalizedSetResult(
            intent_id=intent.intent_id,
            batch_id=intent.batch_id,
            provider_id=self.provider_id,
            assets=tuple(assets),
            observations=tuple(all_obs),
            all_blocking_ok=all_blocking_ok,
        )


def build_plugin(
    config: ProviderConfigSpec,
    *,
    http_client: HttpClient | None = None,
    vault: Vault | None = None,
    base_url: str | None = None,
) -> NanoBanana3Plugin:
    """供 ``ProviderRegistry`` 动态调用的工厂函数。"""
    return NanoBanana3Plugin(config=config, http_client=http_client, vault=vault, base_url=base_url)
