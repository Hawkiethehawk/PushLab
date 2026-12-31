"""Seedream 5.5 供应商插件（``exact_ratio`` + ``two_hop_parallel`` 拓扑）。

设计要点：
- 默认对接方舟 Ark Images HTTP 协议，模型名由 ``config/providers.yaml`` 注入
  （如 ``doubao-seedream-5-5-261028`` 或预览版）；
- 两跳并行拓扑：
  - Hop 1：先生成 ``exact_625``（``1940×1250``）母图，可选挂载冻结快照的
    ``master_reference_paths``；
  - Hop 2：以母图作为 Ref 1 并行生成 ``exact_500``（``1950×1000``）、
    ``exact_265``（``1940×530``）、``exact_160``（``2910×480``）；
- 全部请求受 ``DispatchLedger`` 保护（先占位再发送、严禁重放、超时记为 ``UNKNOWN``）；
- 后处理统一调用 ``finalize_exact_ratio``，零裁剪、零填充、零黑边。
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
from pushlab2.providers.geometry.exact_ratio import finalize_exact_ratio
from pushlab2.providers.prompt_specs import render_seedream_prompt_set

DEFAULT_SEEDREAM_MODEL = "doubao-seedream-5-5-261028"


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
        raise PushLabV2Error(
            "Seedream 响应缺少 data 图像列表",
            error_code="provider_bad_response",
        )
    first = data_list[0]
    if not isinstance(first, dict):
        raise PushLabV2Error("Seedream 响应 data[0] 格式无效", error_code="provider_bad_response")

    b64_data = first.get("b64_json")
    if isinstance(b64_data, str) and b64_data.strip():
        return base64.b64decode(b64_data.strip()), request_id

    image_url = first.get("url")
    if isinstance(image_url, str) and image_url.strip():
        resp = http_client.get(image_url.strip(), max_retries=0, extra_secrets=(api_key,))
        if resp.status_code != 200:
            raise PushLabV2Error(
                f"Seedream 图像下载失败: HTTP {resp.status_code}",
                error_code="provider_download_failed",
            )
        return resp.content, request_id

    raise PushLabV2Error(
        "Seedream 响应既无 b64_json 也无 url",
        error_code="provider_bad_response",
    )


class Seedream55Plugin:
    """Seedream 5.5 精确比例两跳并行生图插件。"""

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

    def capabilities(self) -> CanvasCapabilities:
        return CanvasCapabilities(
            provider_id=self.provider_id,
            geometry_mode="exact_ratio",
            supported_sizes=dict(self.config.supported_sizes),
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
        return ProviderHealthReport(
            provider_id=self.provider_id,
            healthy=True,
            configured=True,
            status="ok",
            message=f"Seedream 5.5 配置就绪（model={self.config.model_name or DEFAULT_SEEDREAM_MODEL}）",
        )

    def render_prompts(
        self,
        intent: CreativeIntent,
        snapshot: ReferencePoolSnapshot,
        *,
        category: CategorySpec | Any = None,
        style_spec: StyleSpec | None = None,
        cta_presets: CtaPresetsConfig | None = None,
    ) -> RenderedPromptSet:
        prompt_set, report = render_seedream_prompt_set(
            intent,
            snapshot,
            category=category,
            target_sizes=TARGET_SIZES,
            render_sizes=self.config.supported_sizes,
            style_spec=style_spec,
            cta_presets=cta_presets,
            provider_id=self.provider_id,
        )
        if not report.passed:
            raise ValidationBlockedError(
                f"Seedream 5.5 提示词规范校验阻断: {'; '.join(report.blocking_issues)}",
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
            "model": self.config.model_name or DEFAULT_SEEDREAM_MODEL,
            "prompt": spec.prompt_text,
            "size": size_str,
            "response_format": "b64_json",
            "watermark": False,
        }
        if ref_paths:
            body["image"] = [_encode_file_data_uri(p) for p in ref_paths]

        req_fp = sha256_hex(f"{self.provider_id}:{spec.spec_key}:{size_str}:{spec.prompt_text}")
        # 红线：必须先 reserve 占位，再发起 HTTP POST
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
            msg = f"Seedream HTTP {resp.status_code}" + (f": {snippet}" if snippet else "")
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
                "topology": "two_hop_parallel",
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
        if len(prompt_set.specs) > self.config.max_calls_per_set:
            raise ValidationBlockedError(
                f"Seedream 5.5 单套请求数超过上限: {len(prompt_set.specs)} > {self.config.max_calls_per_set}"
            )
        base_url, api_key = self._resolve_credentials(vault)
        if not base_url or api_key is None or api_key.is_empty():
            raise ValidationBlockedError("Seedream 5.5 缺少 base_url 或 api_key 凭据")

        out_dir = Path(output_dir)
        by_key = {spec.spec_key: spec for spec in prompt_set.specs}
        if MASTER_SPEC_KEY not in by_key:
            raise ValidationBlockedError(f"Seedream 5.5 缺少母图槽位 {MASTER_SPEC_KEY}")

        # Hop 1 默认不挂载原始商店截图（防止 Seedream 直接复制商店宣传字与无关画面）；显式 master_reference_paths 仍生效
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

        # Hop 2: 仅以 625 母图作为 Ref 1 并行生成其余 3 尺寸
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
        out_dir = Path(output_dir)
        assets: list[FinalizedAsset] = []
        all_obs: list[PixelObservation] = []

        for raw in raw_results:
            target = TARGET_SIZES[raw.spec_key]
            final_path = out_dir / "final" / f"{intent.intent_id}_{raw.spec_key}.png"
            result = finalize_exact_ratio(
                Path(raw.local_path),
                target,
                spec_key=raw.spec_key,
                output_path=final_path,
                strict_drift=False,
            )
            all_obs.extend(result.observations)
            assets.append(
                FinalizedAsset(
                    asset_id=make_asset_id(intent.batch_id, intent.intent_id, raw.spec_key),
                    intent_id=intent.intent_id,
                    batch_id=intent.batch_id,
                    spec_key=raw.spec_key,
                    provider_id=self.provider_id,
                    file_path=str(final_path),
                    width=result.target_size[0],
                    height=result.target_size[1],
                    file_size_bytes=result.file_size_bytes,
                    sha256=result.sha256,
                    observations=result.observations,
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
) -> Seedream55Plugin:
    """供 ``ProviderRegistry`` 动态调用的工厂函数。"""
    return Seedream55Plugin(config=config, http_client=http_client, vault=vault, base_url=base_url)
