"""Codex Native Magpie 配额加权账号池与隔离运行时（Layer 3，洁净实现）。

职责：
- 只读发现本机回环 Magpie 网关（``127.0.0.1`` / ``localhost`` / ``[::1]``）上的 Codex 账号与配额元数据；
- 按剩余配额比例与当前并发权重调度账号，遇 ``429 usage_limit_reached`` 立即标记冷却并支持安全切换；
- 为每次独立会话创建最小临时 ``CODEX_HOME``（退出即清理），严禁泄露邮箱、Token、API Key 或凭据明文。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any
from urllib.request import Request, urlopen

from pushlab2.core.vault import REDACTED_PLACEHOLDER

DEFAULT_MAGPIE_BASE_URL = "http://127.0.0.1:3425"
DEFAULT_ACCOUNT_QUOTA_PCT = 50.0
DEFAULT_QUOTA_COOLDOWN_SECONDS = 300.0
MAX_QUOTA_COOLDOWN_SECONDS = 7 * 24 * 60 * 60.0
ACCOUNT_STRATEGY_QUOTA_WEIGHTED = "quota_weighted"
MAGPIE_PIN_ENV = "PUSHLAB2_MAGPIE_PIN"
MAX_ACCOUNT_CONCURRENCY = 12

_LOOPBACK_URL_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?$")
_MAGPIE_PIN_RE = re.compile(r"^codex/[A-Za-z0-9_.:-]+$")
_EMAIL_RE = re.compile(r"[^\s@]{1,128}@[^\s@]{1,128}")
_TOKEN_SHAPE_RE = re.compile(r"\b(?:eyJ[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{12,})\b")
_SECRET_NAME_RE = re.compile(r"\bSECRET_[A-Za-z0-9_-]+\b")
_SENSITIVE_HEADER_LINE_RE = re.compile(
    r"(?im)^(\s*(?:authorization|proxy-authorization|cookie|set-cookie|x-magpie-account)\s*[:=]).*$"
)
_QUOTED_SECRET_RE = re.compile(
    r"(?i)([\"']?(?:access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|apikey|"
    r"authorization|cookie|secret|password|credential|token)[\"']?\s*[:=]\s*)([\"'])(.*?)(\2)"
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(\b(?:access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|apikey|"
    r"authorization|cookie|secret|password|credential|token)\b\s*[:=]\s*)([^,;\s}\]\"']+)"
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)([^\s,;\"'}]+)")
_RETRY_KEY_RE = re.compile(
    r"(?i)(?:resets?[_-]?in[_-]?seconds?|retry[_-]?(?:after|in)[_-]?seconds?|"
    r"retry[_-]?after|retry[_-]?delay)\s*[\"']?\s*[:=]\s*[\"']?([0-9]+(?:\.[0-9]+)?)"
)
_DURATION_RE = re.compile(
    r"(?i)\b(?:resets?|retry|try\s+again|available)\s+(?:in|after)\s+"
    r"([0-9]+(?:\.[0-9]+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b"
)

_SENSITIVE_KEYS = frozenset(
    {
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "authorization",
        "proxy_authorization",
        "cookie",
        "set_cookie",
        "secret",
        "password",
        "credential",
        "token",
        "x_magpie_account",
    }
)
_ALLOWED_CODEX_FILES = frozenset({"auth.json", "config.toml", "version.json"})


def redact_secret_text(value: Any) -> str:
    """对日志、异常及回执文本执行凭据与身份信息脱敏。"""
    text = "" if value is None else str(value)
    text = _SENSITIVE_HEADER_LINE_RE.sub(rf"\1 {REDACTED_PLACEHOLDER}", text)
    text = _QUOTED_SECRET_RE.sub(rf"\1\2{REDACTED_PLACEHOLDER}\4", text)
    text = _SECRET_ASSIGNMENT_RE.sub(rf"\1{REDACTED_PLACEHOLDER}", text)
    text = _BEARER_RE.sub(rf"\1{REDACTED_PLACEHOLDER}", text)
    text = _TOKEN_SHAPE_RE.sub(REDACTED_PLACEHOLDER, text)
    text = _SECRET_NAME_RE.sub(REDACTED_PLACEHOLDER, text)
    text = _EMAIL_RE.sub("<REDACTED_EMAIL>", text)
    return text


def redact_secret_mapping(value: Any, *, key: str = "") -> Any:
    """递归脱敏嵌套映射与列表中的凭据字段。"""
    normalized_key = key.casefold().replace("-", "_")
    if normalized_key in _SENSITIVE_KEYS:
        return REDACTED_PLACEHOLDER
    if isinstance(value, Mapping):
        return {str(k): redact_secret_mapping(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_secret_mapping(item, key=key) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_secret_mapping(item, key=key) for item in value)
    if isinstance(value, str):
        return redact_secret_text(value)
    return value


def _stable_digest(value: Any, *, namespace: str = "codex-account") -> str:
    raw = f"{namespace}:{value!s}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()


def _safe_account_id(value: Any, *, fallback_index: int = 0) -> str:
    text = "" if value is None else str(value).strip()
    if not text:
        text = f"fallback-{fallback_index}"
    if _EMAIL_RE.search(text) or len(text) > 96:
        return f"codex-{_stable_digest(text)[:16]}"
    if re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", text) and text.startswith("codex-"):
        return text
    return f"codex-{_stable_digest(text)[:16]}"


def _safe_alias(value: Any, *, account_id: str, fallback_index: int = 0) -> str:
    text = "" if value is None else str(value).strip()
    if not text or _EMAIL_RE.search(text):
        return f"codex-{_stable_digest(account_id)[:8]}"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", text).strip("-._")[:24]
    if not cleaned:
        return f"codex-{fallback_index + 1}"
    return f"{cleaned}-{_stable_digest(account_id)[:6]}"


def _as_epoch(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 10_000_000_000:
            number /= 1000.0
        return number
    text = str(value).strip()
    try:
        return _as_epoch(float(text))
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso_or_none(value: float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _clamp_quota(value: Any, default: float = DEFAULT_ACCOUNT_QUOTA_PCT) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = float(default)
    return max(0.0, min(100.0, number))


def _window_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _percent_from_window(window: Mapping[str, Any]) -> float | None:
    for key in ("remaining_quota_pct", "remaining_pct", "remainingPercent", "percent", "quota_remaining"):
        if key in window:
            try:
                return _clamp_quota(float(window[key]))
            except (TypeError, ValueError):
                continue
    remaining = window.get("remaining")
    limit = window.get("limit", window.get("total"))
    if isinstance(remaining, (int, float)) and isinstance(limit, (int, float)) and float(limit) > 0:
        return _clamp_quota(float(remaining) / float(limit) * 100.0)
    if isinstance(remaining, (int, float)) and 0 <= float(remaining) <= 100:
        return _clamp_quota(remaining)
    used = window.get("used")
    if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and float(limit) > 0:
        return _clamp_quota((1.0 - float(used) / float(limit)) * 100.0)
    return None


def quota_percent_from_record(value: Any, default: float = DEFAULT_ACCOUNT_QUOTA_PCT) -> float:
    """合并 5 小时与周配额窗口，取最紧约束窗口的剩余百分比。"""
    if isinstance(value, CodexAccountRecord):
        return _clamp_quota(value.remaining_quota_pct, default)
    if isinstance(value, Mapping):
        direct = value.get("remaining_quota_pct", value.get("remainingQuotaPct"))
        if direct is not None:
            return _clamp_quota(direct, default)
        windows = value.get("windows")
        if isinstance(windows, Mapping):
            windows = [{"name": key, "remaining": item} for key, item in windows.items()]
        if isinstance(windows, Iterable) and not isinstance(windows, (str, bytes, bytearray)):
            primary: list[float] = []
            fallback: list[float] = []
            for window in windows:
                if not isinstance(window, Mapping):
                    continue
                pct = _percent_from_window(window)
                if pct is None:
                    continue
                fallback.append(pct)
                name = _window_name(window.get("name") or window.get("window"))
                if name in {"5h", "5hours", "5hour", "weekly", "7days", "7day", "week"}:
                    primary.append(pct)
            selected = primary or fallback
            if selected:
                return _clamp_quota(min(selected), default)
        for key in ("remaining", "quota_remaining", "quotaRemaining"):
            if key in value:
                return _clamp_quota(value[key], default)
    if isinstance(value, (int, float, str)):
        return _clamp_quota(value, default)
    return _clamp_quota(default, default)


def _iter_mappings(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        for key in ("data", "accounts", "quotas", "items", "results"):
            data = value.get(key)
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, Mapping):
                        yield item
                return
            if isinstance(data, Mapping):
                nested = list(_iter_mappings(data))
                if nested:
                    yield from nested
                    return
        yield value
    elif isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray)):
        for item in value:
            if isinstance(item, Mapping):
                yield item
            elif isinstance(item, CodexAccountRecord):
                yield item.to_dict()


def _identity_values(item: Mapping[str, Any]) -> set[str]:
    values: set[str] = set()
    for key in ("provider", "id", "account_id", "accountId", "pin", "name", "label", "user"):
        raw = item.get(key)
        if raw is not None and str(raw).strip():
            norm = str(raw).strip().casefold()
            values.add(f"{key}:{norm}")
            if key != "provider":
                values.add(norm)
    return values


def _match_quota(account: Mapping[str, Any], quotas: list[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    account_values = _identity_values(account)
    provider = str(account.get("provider") or "").casefold()
    best: tuple[int, Mapping[str, Any]] | None = None
    for quota in quotas:
        score = 0
        if provider and str(quota.get("provider") or "").casefold() == provider:
            score += 4
        score += 3 * len(account_values & _identity_values(quota))
        if quota.get("pin") is not None and account.get("pin") is not None and str(quota.get("pin")) == str(account.get("pin")):
            score += 10
        if quota.get("user") is not None and account.get("user") is not None and str(quota.get("user")) == str(account.get("user")):
            score += 5
        if score and (best is None or score > best[0]):
            best = (score, quota)
    return best[1] if best else None


@dataclass
class CodexAccountRecord:
    """脱敏后的单个 Codex 账号调度状态（不含任何凭据明文）。"""

    account_id: str
    alias: str
    auth_source_path: str | Path | None = None
    credential_loader: Callable[[], Any] | None = field(default=None, repr=False, compare=False)
    remaining_quota_pct: float = DEFAULT_ACCOUNT_QUOTA_PCT
    cooldown_until: float | datetime | str | None = None
    enabled: bool = True
    in_flight: int = 0
    assigned_count: int = 0
    completed_count: int = 0
    quota_exhausted_count: int = 0
    runtime_env: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.account_id = _safe_account_id(self.account_id)
        self.alias = _safe_alias(self.alias, account_id=self.account_id)
        self.remaining_quota_pct = _clamp_quota(self.remaining_quota_pct)
        self.cooldown_until = _as_epoch(self.cooldown_until)
        self.enabled = bool(self.enabled)
        for attr in ("in_flight", "assigned_count", "completed_count", "quota_exhausted_count"):
            try:
                setattr(self, attr, max(0, int(getattr(self, attr))))
            except (TypeError, ValueError):
                setattr(self, attr, 0)
        if self.auth_source_path is not None:
            self.auth_source_path = str(self.auth_source_path)
        self.runtime_env = {
            str(k): str(v) for k, v in dict(self.runtime_env or {}).items() if str(k) and v is not None
        }

    def is_cooling_down(self, now: float | None = None) -> bool:
        if self.cooldown_until is None:
            return False
        return float(now if now is not None else time.time()) < float(self.cooldown_until)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "alias": self.alias,
            "auth_source_name": Path(self.auth_source_path).name if self.auth_source_path else "",
            "remaining_quota_pct": round(float(self.remaining_quota_pct), 3),
            "cooldown_until": _iso_or_none(self.cooldown_until),
            "enabled": bool(self.enabled),
            "in_flight": int(self.in_flight),
            "assigned_count": int(self.assigned_count),
            "completed_count": int(self.completed_count),
            "quota_exhausted_count": int(self.quota_exhausted_count),
        }


class CodexAccountPoolError(RuntimeError):
    """账号池基础异常。"""


class NoAvailableCodexAccountError(CodexAccountPoolError):
    """所有启用账号均处于冷却或配额耗尽状态。"""

    def __init__(
        self,
        message: str = "no available Codex account",
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


@dataclass
class CodexAccountLease:
    """可释放的账号租约。"""

    pool: CodexAccountPool = field(repr=False, compare=False)
    account: CodexAccountRecord
    lease_id: str
    released: bool = False

    @property
    def account_id(self) -> str:
        return self.account.account_id

    @property
    def alias(self) -> str:
        return self.account.alias

    @property
    def remaining_quota_pct(self) -> float:
        return self.account.remaining_quota_pct

    def release(self, *, success: bool = False) -> CodexAccountRecord:
        return self.pool.release(self, success=success)

    def __enter__(self) -> CodexAccountLease:
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> None:
        if not self.released:
            self.pool.release(self, success=exc_type is None)


class CodexAccountPool:
    """线程安全的 Magpie 配额加权账号调度器。"""

    def __init__(
        self,
        accounts: Iterable[CodexAccountRecord | Mapping[str, Any]] | None = None,
        *,
        max_concurrency: int = MAX_ACCOUNT_CONCURRENCY,
        strategy: str = ACCOUNT_STRATEGY_QUOTA_WEIGHTED,
        default_discovery: bool = False,
    ) -> None:
        if type(max_concurrency) is not int or not 1 <= max_concurrency <= MAX_ACCOUNT_CONCURRENCY:
            raise ValueError(f"max_concurrency 必须在 1..{MAX_ACCOUNT_CONCURRENCY} 之间")
        if strategy != ACCOUNT_STRATEGY_QUOTA_WEIGHTED:
            raise ValueError(f"不支持的账号调度策略: {strategy!r}")
        if accounts is None and default_discovery:
            accounts = discover_magpie_codex_accounts()
        self.max_concurrency = max_concurrency
        self.strategy = strategy
        self._lock = threading.Lock()
        self._accounts: dict[str, CodexAccountRecord] = {}
        self._leases: dict[str, str] = {}
        self._rotation = 0
        for index, value in enumerate(accounts or ()):
            record = value if isinstance(value, CodexAccountRecord) else _record_from_mapping(value, index=index)
            self._accounts[record.account_id] = record
        if not self._accounts:
            fallback = _fallback_account()
            self._accounts[fallback.account_id] = fallback

    @property
    def accounts(self) -> tuple[CodexAccountRecord, ...]:
        with self._lock:
            return tuple(self._accounts.values())

    @property
    def account_pool_count(self) -> int:
        with self._lock:
            return len(self._accounts)

    def _available_locked(self, now: float, excluded: set[str]) -> list[tuple[int, CodexAccountRecord, float]]:
        candidates: list[tuple[int, CodexAccountRecord, float]] = []
        for index, account in enumerate(self._accounts.values()):
            if account.account_id in excluded or not account.enabled:
                continue
            if account.is_cooling_down(now):
                continue
            if account.remaining_quota_pct <= 1.0:
                continue
            score = float(account.remaining_quota_pct) / (
                1.0 + float(account.assigned_count) + float(account.in_flight) * 1.5
            )
            candidates.append((index, account, score))
        return candidates

    def acquire(
        self,
        *,
        now: float | None = None,
        exclude_account_ids: Iterable[str] | None = None,
    ) -> CodexAccountLease:
        current = float(now if now is not None else time.time())
        excluded = {str(item) for item in (exclude_account_ids or ())}
        with self._lock:
            if sum(max(0, account.in_flight) for account in self._accounts.values()) >= self.max_concurrency:
                raise NoAvailableCodexAccountError("Codex 账号池已达最大并发上限")
            candidates = self._available_locked(current, excluded)
            if not candidates:
                future = [
                    float(acc.cooldown_until) - current
                    for acc in self._accounts.values()
                    if acc.enabled and acc.cooldown_until is not None and float(acc.cooldown_until) > current
                ]
                retry_after = min(future) if future else None
                raise NoAvailableCodexAccountError(
                    "所有启用的 Codex 账号均在冷却中或配额已耗尽",
                    retry_after_seconds=retry_after,
                )
            total = len(self._accounts)
            anchor = self._rotation % max(1, total)
            candidates.sort(key=lambda item: (-round(item[2], 9), (item[0] - anchor) % total))
            index, account, _score = candidates[0]
            account.assigned_count += 1
            account.in_flight += 1
            self._rotation = (index + 1) % max(1, total)
            lease_id = f"lease-{_stable_digest(f'{account.account_id}:{account.assigned_count}:{time.time_ns()}')[:20]}"
            self._leases[lease_id] = account.account_id
            return CodexAccountLease(self, account, lease_id)

    def _resolve_lease_locked(self, target: CodexAccountLease | CodexAccountRecord | str) -> tuple[str, str | None]:
        if isinstance(target, CodexAccountLease):
            return target.account_id, target.lease_id
        if isinstance(target, CodexAccountRecord):
            return target.account_id, None
        return str(target), None

    def _pop_matching_lease_locked(self, account_id: str) -> None:
        for lease_id, owner in self._leases.items():
            if owner == account_id:
                self._leases.pop(lease_id, None)
                return

    def release(
        self,
        target: CodexAccountLease | CodexAccountRecord | str,
        *,
        success: bool = False,
    ) -> CodexAccountRecord:
        with self._lock:
            account_id, lease_id = self._resolve_lease_locked(target)
            account = self._accounts.get(account_id)
            if account is None:
                raise KeyError(f"未知的 Codex 账号: {account_id}")
            if lease_id is not None:
                if lease_id not in self._leases:
                    if isinstance(target, CodexAccountLease):
                        target.released = True
                    return account
                self._leases.pop(lease_id, None)
            else:
                if account.in_flight <= 0:
                    return account
                self._pop_matching_lease_locked(account_id)
            account.in_flight = max(0, account.in_flight - 1)
            if success:
                account.completed_count += 1
            if isinstance(target, CodexAccountLease):
                target.released = True
            return account

    def mark_quota_exhausted(
        self,
        target: str | CodexAccountLease | CodexAccountRecord,
        retry_after_seconds: float | None = None,
        *,
        now: float | None = None,
    ) -> CodexAccountRecord:
        """标记账号因 429 配额耗尽进入冷却窗口并释放当前租约。"""
        current = float(now if now is not None else time.time())
        with self._lock:
            account_id, lease_id = self._resolve_lease_locked(target)
            account = self._accounts.get(account_id)
            if account is None:
                raise KeyError(f"未知的 Codex 账号: {account_id}")
            try:
                delay = float(retry_after_seconds) if retry_after_seconds is not None else DEFAULT_QUOTA_COOLDOWN_SECONDS
            except (TypeError, ValueError):
                delay = DEFAULT_QUOTA_COOLDOWN_SECONDS
            delay = max(0.0, min(delay, MAX_QUOTA_COOLDOWN_SECONDS))
            account.cooldown_until = current + delay
            account.remaining_quota_pct = min(float(account.remaining_quota_pct), 0.5)
            account.quota_exhausted_count += 1
            if lease_id is not None:
                if lease_id in self._leases:
                    self._leases.pop(lease_id, None)
                    account.in_flight = max(0, account.in_flight - 1)
                if isinstance(target, CodexAccountLease):
                    target.released = True
            elif account.in_flight > 0:
                self._pop_matching_lease_locked(account_id)
                account.in_flight -= 1
            return account

    def set_enabled(self, account_id: str, enabled: bool) -> CodexAccountRecord:
        with self._lock:
            account = self._accounts[str(account_id)]
            account.enabled = bool(enabled)
            return account

    def available_count(self, *, now: float | None = None) -> int:
        current = float(now if now is not None else time.time())
        with self._lock:
            return len(self._available_locked(current, set()))

    def distribution(self) -> list[dict[str, Any]]:
        with self._lock:
            return [account.to_dict() for account in self._accounts.values()]

    def summary(self, *, now: float | None = None) -> dict[str, Any]:
        return {
            "account_pool_count": self.account_pool_count,
            "available_accounts": self.available_count(now=now),
            "account_strategy": self.strategy,
            "accounts": self.distribution(),
        }


def _record_from_mapping(
    value: Mapping[str, Any],
    *,
    index: int = 0,
    quota: Mapping[str, Any] | None = None,
) -> CodexAccountRecord:
    raw_id = value.get("account_id", value.get("accountId"))
    if raw_id is None:
        raw_id = value.get("id", value.get("user", value.get("label", f"fallback-{index}")))
    account_id = _safe_account_id(raw_id, fallback_index=index)
    alias = value.get("alias", value.get("accountAlias", value.get("label", value.get("name"))))
    quota_value = value.get("remaining_quota_pct", value.get("remainingQuotaPct"))
    if quota_value is None:
        quota_value = quota if quota is not None else value
    loader = value.get("credential_loader")
    if not callable(loader):
        loader = None
    runtime_env = value.get("runtime_env", value.get("runtimeEnv", {}))
    return CodexAccountRecord(
        account_id=account_id,
        alias=_safe_alias(alias, account_id=account_id, fallback_index=index),
        auth_source_path=value.get("auth_source_path", value.get("authSourcePath")),
        credential_loader=loader,
        remaining_quota_pct=quota_percent_from_record(quota_value),
        cooldown_until=value.get("cooldown_until", value.get("cooldownUntil")),
        enabled=bool(value.get("enabled", value.get("on", True))),
        in_flight=value.get("in_flight", value.get("inFlight", 0)),
        assigned_count=value.get("assigned_count", value.get("assignedCount", 0)),
        completed_count=value.get("completed_count", value.get("completedCount", 0)),
        quota_exhausted_count=value.get("quota_exhausted_count", value.get("quotaExhaustedCount", 0)),
        runtime_env=runtime_env if isinstance(runtime_env, Mapping) else {},
    )


def _fallback_account() -> CodexAccountRecord:
    """回退单账号严禁隐式复制用户主目录 ``~/.codex/auth.json``。"""

    def load() -> Path:
        home = os.environ.get("CODEX_HOME")
        if home:
            source = Path(home).expanduser() / "auth.json"
            primary = Path.home() / ".codex" / "auth.json"
            if source.is_file() and not (primary.exists() and source.samefile(primary)):
                return source
        raise RuntimeError("未配置独立的 CODEX_HOME 或可用的 Magpie 网关账号")

    return CodexAccountRecord(
        account_id=_safe_account_id("default"),
        alias="codex-default",
        credential_loader=load,
        remaining_quota_pct=DEFAULT_ACCOUNT_QUOTA_PCT,
        enabled=True,
    )


def _magpie_account_loader(pin: str, root: str) -> Callable[[], Mapping[str, Any]]:
    """生成隔离 ``config.toml`` 与私有环境变量以锁定 Magpie 路由。"""

    def load() -> Mapping[str, Any]:
        if not _MAGPIE_PIN_RE.fullmatch(pin):
            raise ValueError("Magpie Codex 账号 pin 格式无效")
        config = (
            'model_provider = "magpie"\n'
            "[model_providers.magpie]\n"
            'name = "magpie"\n'
            f'base_url = "{root}/v1"\n'
            f'model_catalog_url = "{root}/v1/codex/models"\n'
            'wire_api = "responses"\n'
            "supports_websockets = false\n"
            "request_max_retries = 0\n"
            "stream_max_retries = 0\n"
            'http_headers = { "x-openai-actor-authorization" = "magpie" }\n'
            f'env_http_headers = {{ "X-Magpie-Account" = "{MAGPIE_PIN_ENV}" }}\n'
        )
        return {
            "files": {"config.toml": config},
            "env": {MAGPIE_PIN_ENV: pin},
        }

    return load


def _fetch_json(url: str, timeout_seconds: float) -> Any:
    request = Request(url, method="GET", headers={"Accept": "application/json"})
    with urlopen(request, timeout=timeout_seconds) as response:
        return json.loads(response.read().decode("utf-8"))


def discover_magpie_codex_accounts(
    accounts: Iterable[CodexAccountRecord | Mapping[str, Any]] | Mapping[str, Any] | None = None,
    quotas: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    *,
    base_url: str | None = None,
    timeout_seconds: float = 1.5,
    include_disabled: bool = False,
    fallback_to_default: bool = True,
) -> list[CodexAccountRecord]:
    """只读发现启用的 Magpie Codex 账号与配额信息（强制仅允许本机回环地址）。"""
    root = (base_url or os.environ.get("MAGPIE_BASE_URL") or DEFAULT_MAGPIE_BASE_URL).rstrip("/")
    if not _LOOPBACK_URL_RE.fullmatch(root):
        raise ValueError("Magpie 账号路由仅允许本机回环地址 (127.0.0.1 / localhost / [::1])")
    from_gateway = accounts is None
    supplied_accounts: Any = accounts
    supplied_quotas: Any = quotas
    if from_gateway:
        try:
            supplied_accounts = _fetch_json(f"{root}/v1/magpie/accounts", timeout_seconds)
        except Exception:
            supplied_accounts = None
        if supplied_quotas is None:
            try:
                supplied_quotas = _fetch_json(f"{root}/v1/magpie/quotas", timeout_seconds)
            except Exception:
                supplied_quotas = None

    account_items = list(_iter_mappings(supplied_accounts)) if supplied_accounts is not None else []
    quota_items = list(_iter_mappings(supplied_quotas)) if supplied_quotas is not None else []
    discovered: list[CodexAccountRecord] = []
    for index, raw in enumerate(account_items):
        if isinstance(raw, CodexAccountRecord):
            if include_disabled or raw.enabled:
                discovered.append(raw)
            continue
        provider = str(raw.get("provider") or "").casefold()
        kind = str(raw.get("kind") or "").casefold()
        if provider not in {"", "codex"} and kind != "codex":
            continue
        if from_gateway:
            if provider != "codex" or kind not in {"", "account"}:
                continue
            raw = {k: raw[k] for k in ("provider", "id", "pin", "on", "enabled", "user") if k in raw}
        enabled = raw.get("enabled", raw.get("on", True)) is not False
        if not enabled and not include_disabled:
            continue
        quota = _match_quota(raw, quota_items)
        record = _record_from_mapping(raw, index=index, quota=quota)
        if record.credential_loader is None and not record.auth_source_path:
            raw_id = raw.get("id") or raw.get("account_id") or raw.get("accountId")
            pin = str(raw.get("pin") or (f"codex/{raw_id}" if raw_id else ""))
            if raw_id and pin != f"codex/{raw_id}":
                raise ValueError("Magpie 账号 pin 与 id 不一致")
            if pin:
                record.account_id = f"codex-{_stable_digest(pin)[:16]}"
                record.alias = _safe_alias(None, account_id=record.account_id)
                record.credential_loader = _magpie_account_loader(pin, root)
        if record.remaining_quota_pct <= 1.0 and quota:
            windows = quota.get("windows") or []
            if isinstance(windows, Mapping):
                windows = [{"name": name, "remaining": rem} for name, rem in windows.items()]
            reset_values: list[float] = []
            for window in windows:
                if not isinstance(window, Mapping):
                    continue
                pct = _percent_from_window(window)
                if pct is not None and pct <= 1.0:
                    epoch = _as_epoch(window.get("resetsAt", window.get("resetAt")))
                    if epoch is not None:
                        reset_values.append(epoch)
            if reset_values:
                record.cooldown_until = max(reset_values)
        discovered.append(record)
    if discovered:
        return discovered
    return [_fallback_account()] if fallback_to_default else []


def _load_credential_material(account: CodexAccountRecord) -> tuple[dict[str, bytes], dict[str, str]]:
    files: dict[str, bytes] = {}
    env: dict[str, str] = dict(account.runtime_env)
    material: Any = None
    if account.credential_loader is not None:
        try:
            material = account.credential_loader()
        except Exception:
            raise RuntimeError("Codex 账号凭据加载器执行失败") from None
    if isinstance(material, Mapping):
        raw_files = material.get("files") if isinstance(material.get("files"), Mapping) else material
        if isinstance(material.get("env"), Mapping):
            env.update({str(k): str(v) for k, v in material["env"].items() if v is not None})
        if isinstance(raw_files, Mapping):
            for name, payload in raw_files.items():
                safe_name = Path(str(name)).name
                if safe_name not in _ALLOWED_CODEX_FILES:
                    continue
                if isinstance(payload, Path) and payload.is_file():
                    files[safe_name] = payload.read_bytes()
                elif isinstance(payload, bytes):
                    files[safe_name] = payload
                elif isinstance(payload, str):
                    files[safe_name] = payload.encode("utf-8")
    elif isinstance(material, (str, os.PathLike)):
        source = Path(material).expanduser()
        if source.is_file() and source.name in _ALLOWED_CODEX_FILES:
            files[source.name] = source.read_bytes()
        elif source.is_dir():
            for name in _ALLOWED_CODEX_FILES:
                candidate = source / name
                if candidate.is_file():
                    files[name] = candidate.read_bytes()
    if not files and account.auth_source_path:
        source = Path(account.auth_source_path).expanduser()
        if source.is_file() and source.name in _ALLOWED_CODEX_FILES:
            files[source.name] = source.read_bytes()
        elif source.is_dir():
            for name in _ALLOWED_CODEX_FILES:
                candidate = source / name
                if candidate.is_file():
                    files[name] = candidate.read_bytes()
    return files, {k: v for k, v in env.items() if k.upper() != "CODEX_HOME"}


@contextmanager
def isolated_account_runtime(
    account: CodexAccountRecord | CodexAccountLease | Mapping[str, Any],
    *,
    parent_dir: str | Path | None = None,
) -> Iterator[tuple[Path, dict[str, str]]]:
    """为单次会话创建最小临时 ``CODEX_HOME`` 并在退出时彻底清理。"""
    record = account.account if isinstance(account, CodexAccountLease) else account
    if not isinstance(record, CodexAccountRecord):
        record = _record_from_mapping(record)
    root = Path(tempfile.mkdtemp(prefix="pl2-codex-home-", dir=str(parent_dir) if parent_dir else None))
    try:
        files, env = _load_credential_material(record)
        for name, payload in files.items():
            target = root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        yield root, env
    finally:
        def _on_exc(func: Callable[..., Any], path: str, _exc: Any) -> None:
            try:
                os.chmod(path, 0o700)
                func(path)
            except OSError:
                raise RuntimeError("无法清理临时 CODEX_HOME 目录") from None

        shutil.rmtree(root, ignore_errors=False, onexc=_on_exc)


@dataclass(frozen=True)
class QuotaExhaustion:
    """429 ``usage_limit_reached`` 配额耗尽判定结果。"""

    quota_exhausted: bool
    retry_after_seconds: float | None = None
    reason: str = ""


def _retry_after_from_mapping(value: Any, depth: int = 0) -> float | None:
    if depth > 5:
        return None
    if isinstance(value, Mapping):
        for key, item in value.items():
            norm = re.sub(r"[^a-z0-9]", "", str(key).casefold())
            if norm in {
                "resetsinseconds",
                "retryafterseconds",
                "retryinseconds",
                "retryaftersec",
                "retrydelayseconds",
            }:
                try:
                    return max(0.0, float(item))
                except (TypeError, ValueError):
                    pass
            nested = _retry_after_from_mapping(item, depth + 1)
            if nested is not None:
                return nested
    elif isinstance(value, (list, tuple)):
        for item in value:
            nested = _retry_after_from_mapping(item, depth + 1)
            if nested is not None:
                return nested
    return None


def parse_quota_exhaustion(value: Any) -> QuotaExhaustion:
    """仅将显式 ``429`` + ``usage_limit_reached`` 判定为可安全切换账号的配额耗尽。"""
    if isinstance(value, Mapping):
        text = " ".join(
            str(value.get(key, ""))
            for key in ("status", "status_code", "statusCode", "code", "type", "error", "message", "detail")
        )
    else:
        text = str(value or "")
    folded = text.casefold()
    has_limit = "usage_limit_reached" in folded or "usage limit reached" in folded
    has_429 = bool(re.search(r"\b429\b", folded)) or "too many requests" in folded
    if not has_limit or not has_429:
        return QuotaExhaustion(False)
    retry = _retry_after_from_mapping(value)
    if retry is None:
        match = _RETRY_KEY_RE.search(text)
        if match:
            retry = float(match.group(1))
    if retry is None:
        match = _DURATION_RE.search(text)
        if match:
            amount = float(match.group(1))
            unit = match.group(2).casefold()
            if unit.startswith("m"):
                amount *= 60.0
            elif unit.startswith("h"):
                amount *= 3600.0
            retry = amount
    if retry is not None:
        retry = max(0.0, min(float(retry), MAX_QUOTA_COOLDOWN_SECONDS))
    return QuotaExhaustion(True, retry, "429 usage_limit_reached")


__all__ = [
    "ACCOUNT_STRATEGY_QUOTA_WEIGHTED",
    "DEFAULT_ACCOUNT_QUOTA_PCT",
    "DEFAULT_MAGPIE_BASE_URL",
    "DEFAULT_QUOTA_COOLDOWN_SECONDS",
    "MAGPIE_PIN_ENV",
    "MAX_ACCOUNT_CONCURRENCY",
    "CodexAccountLease",
    "CodexAccountPool",
    "CodexAccountPoolError",
    "CodexAccountRecord",
    "NoAvailableCodexAccountError",
    "QuotaExhaustion",
    "discover_magpie_codex_accounts",
    "isolated_account_runtime",
    "parse_quota_exhaustion",
    "quota_percent_from_record",
    "redact_secret_mapping",
    "redact_secret_text",
]
