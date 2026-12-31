"""轻量 httpx 客户端封装：统一超时、凭据脱敏与禁止 POST 盲目重放。"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import httpx

from pushlab2.core.errors import PushLabV2Error, UncertainDispatchError, ValidationBlockedError
from pushlab2.core.vault import RedactedSecret, redact_text


class HttpClient:
    """受控 HTTP 客户端。

    安全红线：
    - 变更型 POST 请求默认 ``allow_retry=False``，禁止在超时/断连后自动重放；
    - 变更型 POST 发生超时或传输中断时映射为 ``UncertainDispatchError``（退出码 30）；
    - 所有异常消息自动剔除请求头与已知敏感明文。
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = 60.0,
        transport: httpx.BaseTransport | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self._owns_client = client is None
        self._client = (
            client
            if client is not None
            else httpx.Client(
                timeout=httpx.Timeout(timeout_seconds),
                transport=transport,
                follow_redirects=False,
            )
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @staticmethod
    def _unwrap_headers(
        headers: Mapping[str, str | RedactedSecret] | None,
    ) -> tuple[dict[str, str], list[str]]:
        if not headers:
            return {}, []
        resolved: dict[str, str] = {}
        secrets_to_redact: list[str] = []
        for k, v in headers.items():
            if isinstance(v, RedactedSecret):
                raw = v.reveal()
                resolved[k] = raw
                secrets_to_redact.append(raw)
                # 常见 Bearer Token 格式一并纳入脱敏
                if raw.lower().startswith("bearer "):
                    secrets_to_redact.append(raw[7:].strip())
            else:
                resolved[k] = v
                if k.lower() in {"authorization", "x-api-key", "api-key", "proxy-authorization"}:
                    secrets_to_redact.append(v)
                    if v.lower().startswith("bearer "):
                        secrets_to_redact.append(v[7:].strip())
        return resolved, secrets_to_redact

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str | RedactedSecret] | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        timeout_seconds: float | None = None,
        allow_retry: bool = False,
        max_retries: int = 0,
        extra_secrets: Iterable[str | RedactedSecret] = (),
    ) -> httpx.Response:
        verb = method.upper().strip()
        if verb == "POST" and (allow_retry or max_retries > 0):
            raise ValidationBlockedError("变更型 POST 请求禁止启用自动重试或重放（allow_retry 必须为 False）")

        resolved_headers, header_secrets = self._unwrap_headers(headers)
        all_secrets: list[str | RedactedSecret] = [*header_secrets, *extra_secrets]
        attempts = 1 + (max(0, max_retries) if allow_retry and verb != "POST" else 0)
        timeout = httpx.Timeout(timeout_seconds) if timeout_seconds is not None else self._client.timeout

        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                response = self._client.request(
                    verb,
                    url,
                    headers=resolved_headers,
                    params=params,
                    json=json_body,
                    content=content,
                    timeout=timeout,
                )
                return response
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                safe_msg = redact_text(str(exc), all_secrets)
                if verb == "POST":
                    raise UncertainDispatchError(
                        f"POST 请求传输异常，远端状态未知（严禁自动重放）: {safe_msg}",
                        details={"method": verb, "error_type": type(exc).__name__},
                    ) from None
                if attempt + 1 >= attempts:
                    raise PushLabV2Error(
                        f"{verb} 请求失败: {safe_msg}",
                        error_code="http_transport_error",
                        details={"method": verb, "error_type": type(exc).__name__},
                    ) from None
            except Exception as exc:
                safe_msg = redact_text(str(exc), all_secrets)
                raise PushLabV2Error(
                    f"{verb} 请求出现未预期错误: {safe_msg}",
                    error_code="http_unexpected_error",
                    details={"method": verb, "error_type": type(exc).__name__},
                ) from None

        safe_msg = redact_text(str(last_exc) if last_exc else "unknown", all_secrets)
        raise PushLabV2Error(f"{verb} 请求失败: {safe_msg}", error_code="http_transport_error")

    def get(
        self,
        url: str,
        *,
        headers: Mapping[str, str | RedactedSecret] | None = None,
        params: Mapping[str, Any] | None = None,
        timeout_seconds: float | None = None,
        max_retries: int = 0,
        extra_secrets: Iterable[str | RedactedSecret] = (),
    ) -> httpx.Response:
        return self.request(
            "GET",
            url,
            headers=headers,
            params=params,
            timeout_seconds=timeout_seconds,
            allow_retry=max_retries > 0,
            max_retries=max_retries,
            extra_secrets=extra_secrets,
        )

    def post_once(
        self,
        url: str,
        *,
        headers: Mapping[str, str | RedactedSecret] | None = None,
        json_body: Any = None,
        content: bytes | None = None,
        timeout_seconds: float | None = None,
        extra_secrets: Iterable[str | RedactedSecret] = (),
    ) -> httpx.Response:
        """单次发送 POST 请求，绝不自动重试。"""
        return self.request(
            "POST",
            url,
            headers=headers,
            json_body=json_body,
            content=content,
            timeout_seconds=timeout_seconds,
            allow_retry=False,
            max_retries=0,
            extra_secrets=extra_secrets,
        )
