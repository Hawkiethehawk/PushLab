"""GPT Image 2.6 供应商插件（``safe_band_extract`` + ``sequential_anchored`` 拓扑）。

设计要点：
- 通过 ``openai_images`` HTTP 协议调用（支持 ``gpt-image-2.6-grsai`` 或可配置变体）；
- 顺序锚定拓扑（消除旧版跨源身份漂移）：
  - Step 1：先生成 ``exact_625``（``1536×1024``）母图作为唯一 Ref 1 锚点；
  - Step 2–4：依次以母图作为唯一 Ref 1 锚点生成 ``exact_500``（``1536×1024``）、
    ``exact_265``（``1920×832``）、``exact_160``（``1920×832``）；
- 后处理统一调用 ``extract_safe_band`` 执行零畸变、零填充提取。
"""

from __future__ import annotations

import base64
from collections.abc import Sequence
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
    make_asset_id,
    resolve_provider_secret,
)
from pushlab2.providers.geometry.safe_band import extract_safe_band
from pushlab2.providers.prompt_specs import render_gpt_image_prompt_set

DEFAULT_GPT_IMAGE_MODEL = "gpt-image-2.6-grsai"
_SEQUENTIAL_ORDER: tuple[str, ...] = ("exact_625", "exact_500", "exact_265", "exact_160")


def _encode_file_data_uri(path: Path) -> str:
    raw = path.read_bytes()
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
        raise PushLabV2Error("GPT Image 响应缺少 data 列表", error_code="provider_bad_response")
    first = data_list[0]
    if not isinstance(first, dict):
        raise PushLabV2Error("GPT Image 响应 data[0] 格式无效", error_code="provider_bad_response")

    b64_data = first.get("b64_json")
    if isinstance(b64_data, str) and b64_data.strip():
        return base64.b64decode(b64_data.strip()), request_id

    image_url = first.get("url")
    if isinstance(image_url, str) and image_url.strip():
        resp = http_client.get(image_url.strip(), max_retries=0, extra_secrets=(api_key,))
        if resp.status_code != 200:
            raise PushLabV2Error(
                f"GPT Image 图像下载失败: HTTP {resp.status_code}",
                error_code="provider_download_failed",
            )
        return resp.content, request_id

    raise PushLabV2Error("GPT Image 响应既无 b64_json 也无 url", error_code="provider_bad_response")


class GptImage26Plugin:
    """GPT Image 2.6 Safe-Band 顺序锚定生图插件。"""

    def __init__(
        self,
        config: ProviderConfigSpec,
        *,
        http_client: HttpClient | None = None,
        vault: Vault | None = None,
        base_url: str | None = None,
        model_override: str | None = None,
    ) -> None:
        self.config = config
        self.provider_id = config.provider_id
        self._http_client = http_client if http_client is not None else HttpClient(timeout_seconds=config.timeout_seconds)
        self._vault = vault
        self._base_url_override = base_url.rstrip("/") if base_url else None
        self._model_override = model_override.strip() if model_override else None

    @property
    def model_name(self) -> str:
        return self._model_override or self.config.model_name or DEFAULT_GPT_IMAGE_MODEL

    def capabilities(self) -> CanvasCapabilities:
        return CanvasCapabilities(
            provider_id=self.provider_id,
            geometry_mode="safe_band_extract",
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
            message=f"GPT Image 2.6 配置就绪（model={self.model_name}）",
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
        prompt_set, report = render_gpt_image_prompt_set(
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
                f"GPT Image 2.6 提示词规范校验阻断: {'; '.join(report.blocking_issues)}",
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
        master_anchor_path: Path | None,
    ) -> RawGenerationResult:
        req_w, req_h = spec.slot.render_size
        size_str = f"{req_w}x{req_h}"
        body: dict[str, Any] = {
            "model": self.model_name,
            "prompt": spec.prompt_text,
            "size": size_str,
            "n": 1,
            "response_format": "b64_json",
        }
        # 严格单源 Ref 1 锚点：衍生图仅绑定本套 625 母图，杜绝跨源身份漂移
        if master_anchor_path is not None:
            body["reference_images"] = [_encode_file_data_uri(master_anchor_path)]

        req_fp = sha256_hex(f"{self.provider_id}:{self.model_name}:{spec.spec_key}:{size_str}:{spec.prompt_text}")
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
            msg = f"GPT Image HTTP {resp.status_code}" + (f": {snippet}" if snippet else "")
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
                "topology": "sequential_anchored",
                "requested_size": [req_w, req_h],
                "anchored_to_master": master_anchor_path is not None,
                "ref_count": 1 if master_anchor_path is not None else 0,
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
    ) -> list[RawGenerationResult]:
        if len(prompt_set.specs) > self.config.max_calls_per_set:
            raise ValidationBlockedError(
                f"GPT Image 2.6 单套请求数超过上限: {len(prompt_set.specs)} > {self.config.max_calls_per_set}"
            )
        base_url, api_key = self._resolve_credentials(vault)
        if not base_url or api_key is None or api_key.is_empty():
            raise ValidationBlockedError("GPT Image 2.6 缺少 base_url 或 api_key 凭据")

        out_dir = Path(output_dir)
        by_key = {spec.spec_key: spec for spec in prompt_set.specs}
        if MASTER_SPEC_KEY not in by_key:
            raise ValidationBlockedError(f"GPT Image 2.6 缺少母图槽位 {MASTER_SPEC_KEY}")

        # 严格顺序锚定：母图无外部混源参考，生成后作为唯一 Ref 1 传递给其余尺寸
        ordered_keys = [k for k in _SEQUENTIAL_ORDER if k in by_key]
        for k in by_key:
            if k not in ordered_keys:
                ordered_keys.append(k)

        results: list[RawGenerationResult] = []
        master_anchor_path: Path | None = None
        for spec_key in ordered_keys:
            res = self._dispatch_one(
                by_key[spec_key],
                run_id=run_id,
                intent_id=prompt_set.intent_id,
                output_dir=out_dir,
                ledger=ledger,
                base_url=base_url,
                api_key=api_key,
                master_anchor_path=None if spec_key == MASTER_SPEC_KEY else master_anchor_path,
            )
            results.append(res)
            if spec_key == MASTER_SPEC_KEY:
                master_anchor_path = Path(res.local_path)

        return results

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
            extracted = extract_safe_band(
                Path(raw.local_path),
                target,
                spec_key=raw.spec_key,
                centering_y=0.48,
                output_path=final_path,
            )
            all_obs.extend(extracted.observations)
            assets.append(
                FinalizedAsset(
                    asset_id=make_asset_id(intent.batch_id, intent.intent_id, raw.spec_key),
                    intent_id=intent.intent_id,
                    batch_id=intent.batch_id,
                    spec_key=raw.spec_key,
                    provider_id=self.provider_id,
                    file_path=str(final_path),
                    width=extracted.target_size[0],
                    height=extracted.target_size[1],
                    file_size_bytes=extracted.file_size_bytes,
                    sha256=extracted.sha256,
                    observations=extracted.observations,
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
    model_override: str | None = None,
) -> GptImage26Plugin:
    """供 ``ProviderRegistry`` 动态调用的工厂函数。"""
    return GptImage26Plugin(
        config=config,
        http_client=http_client,
        vault=vault,
        base_url=base_url,
        model_override=model_override,
    )
