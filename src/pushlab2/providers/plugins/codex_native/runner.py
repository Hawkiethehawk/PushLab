"""Codex Native CLI 单会话运行器与 JSONL 事件解析器（Layer 3，洁净实现）。

职责：
- 在隔离临时 ``CODEX_HOME`` 中锁定 Magpie 路由并清除潜在冲突的 OpenAI/Codex 直连环境变量；
- 支持 Windows npm ``.cmd`` / 包装脚本启动与 ``CREATE_NO_WINDOW``；
- 解析 CLI / Desktop JSONL 事件流，检测跨线程污染（``cross_thread_violation``）并识别 429 配额耗尽；
- 提供无凭据泄露的 ``probe_cli_status()``；严禁在超时或不确定状态下自动重试。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
from urllib.parse import unquote, urlparse

from pushlab2.core.vault import REDACTED_PLACEHOLDER
from pushlab2.providers.plugins.codex_native.account_pool import (
    MAGPIE_PIN_ENV,
    CodexAccountLease,
    CodexAccountRecord,
    isolated_account_runtime,
    parse_quota_exhaustion,
    redact_secret_text,
)

CODEX_NATIVE_TOPOLOGY = "native_tool_session"
DEFAULT_CODEX_MODEL = "codex-native-image"
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"})
_PATH_KEY_RE = re.compile(
    r"(?:path|file|filename|filepath|uri|image|artifact|output|source|raw|delivered)",
    re.IGNORECASE,
)
_PATH_TOKEN_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|\\\\|/|(?:\.\.?[\\/])|(?:raw_sources|delivered|output|images?)[\\/])"
    r"[^\"'`<>\s]+",
    re.IGNORECASE,
)
_KNOWN_EVENT_TYPES = frozenset(
    {
        "thread.started",
        "thread.completed",
        "thread.failed",
        "thread.finished",
        "item.started",
        "item.completed",
        "item.failed",
        "item.updated",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "image.generation",
        "image_generation",
        "image_gen.generation",
        "item_completed",
        "item_started",
    }
)
_CONFLICTING_ENV_VARS = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "OPENAI_ORG_ID")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _decode_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _safe_output(value: Any, pin: str = "") -> str:
    text = _decode_text(value)
    if pin:
        text = text.replace(pin, "<ACCOUNT>").replace(pin.removeprefix("codex/"), "<ACCOUNT>")
    return redact_secret_text(text)


def _windows_shell_required(command: Sequence[str]) -> bool:
    """在 Windows 下允许解析 npm 安装的 ``.cmd`` / 无后缀包装脚本。"""
    if sys.platform != "win32" or not command:
        return False
    suffix = Path(str(command[0])).suffix.casefold()
    return suffix not in {".exe", ".com"}


def _sanitized_command(command: Iterable[str]) -> list[str]:
    safe: list[str] = []
    redact_next = False
    for raw in command:
        token = str(raw)
        if redact_next:
            safe.append(REDACTED_PLACEHOLDER)
            redact_next = False
            continue
        lowered = token.casefold()
        if lowered in {"--api-key", "--token", "--cookie", "--authorization"}:
            safe.append(token)
            redact_next = True
            continue
        if any(marker in lowered for marker in ("token=", "apikey=", "api_key=", "authorization=")):
            safe.append(REDACTED_PLACEHOLDER)
            continue
        safe.append(token)
    return safe


def _snapshot_files(directory: Path | None) -> list[str]:
    if directory is None or not directory.exists() or not directory.is_dir():
        return []
    files: list[str] = []
    for path in directory.rglob("*"):
        if path.is_file():
            try:
                files.append(str(path.resolve()))
            except OSError:
                files.append(str(path))
    return sorted(files)


def _normalise_event_type(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().lower().replace("_", ".")


def _map_event_type(record: Mapping[str, Any]) -> str:
    for key in ("type", "event_type", "eventType", "kind", "name"):
        val = record.get(key)
        if isinstance(val, str):
            norm = _normalise_event_type(val)
            if norm in _KNOWN_EVENT_TYPES or norm.startswith(("thread.", "item.", "turn.")):
                return norm
    return ""


def _iter_maps(value: Any, *, _seen: set[int] | None = None) -> Iterable[Mapping[str, Any]]:
    if _seen is None:
        _seen = set()
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in _seen:
            return
        _seen.add(marker)
        yield value
        for child in value.values():
            yield from _iter_maps(child, _seen=_seen)
    elif isinstance(value, list):
        marker = id(value)
        if marker in _seen:
            return
        _seen.add(marker)
        for child in value:
            yield from _iter_maps(child, _seen=_seen)


def _is_image_generation_map(record: Mapping[str, Any]) -> bool:
    for key in ("tool", "kind", "type", "generator", "event_type", "eventType"):
        val = record.get(key)
        if isinstance(val, str):
            norm = val.strip().lower().replace("_", ".")
            if "image.generation" in norm or "image.gen.generation" in norm:
                return True
    return False


def _candidate_item_ids(record: Mapping[str, Any]) -> list[str]:
    result: list[str] = []
    is_gen = _is_image_generation_map(record)
    for key in ("item_id", "itemId"):
        val = record.get(key)
        if isinstance(val, (str, int)) and str(val).strip():
            result.append(str(val).strip())
    event_type = _map_event_type(record)
    if (
        event_type.startswith("item.")
        or event_type in {"image.generation", "image.gen.generation"}
        or is_gen
    ):
        val = record.get("id")
        if isinstance(val, (str, int)) and str(val).strip():
            result.append(str(val).strip())
    for key in ("item", "generation", "payload", "event", "data", "result"):
        child = record.get(key)
        if isinstance(child, Mapping) and (
            key == "item" or _is_image_generation_map(child) or event_type.startswith("item.")
        ):
            result.extend(_candidate_item_ids(child))
    return list(dict.fromkeys(result))


def _clean_path(value: Any) -> str | None:
    if isinstance(value, Path):
        return str(value)
    if not isinstance(value, str):
        return None
    text = value.strip().strip("\"'` ")
    if not text:
        return None
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        text = unquote(parsed.path or "")
        if parsed.netloc and not text.startswith("//"):
            text = f"//{parsed.netloc}{text}"
        if re.match(r"^/[A-Za-z]:[\\/]", text):
            text = text[1:]
    text = text.rstrip(".,;:)]}>")
    if not text or text.lower().startswith(("http://", "https://")):
        return None
    return text


def _looks_like_path(value: str, *, key_hint: str = "") -> bool:
    if value.lower().startswith(("http://", "https://")):
        return False
    if Path(value.replace("\\", "/")).suffix.lower() in _IMAGE_SUFFIXES:
        return True
    if _PATH_KEY_RE.search(key_hint):
        return bool("/" in value or "\\" in value or value.startswith((".", "~")) or re.match(r"^[A-Za-z]:", value))
    return bool(_PATH_TOKEN_RE.search(value))


def _extract_paths(value: Any, *, key_hint: str = "") -> list[str]:
    found: list[str] = []

    def add(candidate: Any, hint: str) -> None:
        cleaned = _clean_path(candidate)
        if cleaned and _looks_like_path(cleaned, key_hint=hint) and cleaned not in found:
            found.append(cleaned)

    def walk(current: Any, hint: str) -> None:
        if isinstance(current, Mapping):
            for key, child in current.items():
                key_text = str(key)
                if isinstance(child, (str, Path)):
                    if _PATH_KEY_RE.search(key_text) or _PATH_KEY_RE.search(hint):
                        add(child, key_text)
                    elif key_text.lower() in {"output", "result", "content", "message", "text", "detail"}:
                        for token in _PATH_TOKEN_RE.findall(str(child)):
                            add(token, key_text)
                walk(child, key_text)
        elif isinstance(current, (list, tuple)):
            for child in current:
                walk(child, hint)
        elif isinstance(current, (str, Path)) and (_PATH_KEY_RE.search(hint) or _PATH_TOKEN_RE.search(str(current))):
            add(current, hint)

    walk(value, key_hint)
    return found


def _ordered_unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(str(v) for v in values if str(v)))


@dataclass
class CodexConversationTrace:
    """从单次 Codex CLI/Desktop JSONL 流中解析出的结构化证据。"""

    thread_id: str | None = None
    thread_ids: list[str] = field(default_factory=list)
    thread_started_count: int = 0
    image_item_ids: list[str] = field(default_factory=list)
    image_paths: list[str] = field(default_factory=list)
    native_paths: list[str] = field(default_factory=list)
    new_files: list[str] = field(default_factory=list)
    thread_files: list[str] = field(default_factory=list)
    json_line_count: int = 0
    non_json_line_count: int = 0
    line_count: int = 0
    event_count: int = 0
    cross_thread_violation: bool = False
    completed: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_codex_jsonl_stream(
    lines: Iterable[str | bytes | Mapping[str, Any]],
    *,
    thread_dir: str | os.PathLike[str] | None = None,
    pre_existing_files: Iterable[str] | None = None,
) -> CodexConversationTrace:
    """解析单会话 JSONL 事件流并对比目录快照发现新增图片。"""
    root = Path(thread_dir).expanduser() if thread_dir is not None else None
    thread_ids: list[str] = []
    image_item_ids: list[str] = []
    native_paths: list[str] = []
    json_count = 0
    non_json_count = 0
    line_count = 0
    event_count = 0
    thread_started_count = 0
    completed = False

    for raw_line in lines:
        line_count += 1
        if isinstance(raw_line, Mapping):
            record: Any = dict(raw_line)
        else:
            text = _decode_text(raw_line).strip()
            if not text:
                non_json_count += 1
                continue
            try:
                record = json.loads(text)
            except (TypeError, ValueError, json.JSONDecodeError):
                non_json_count += 1
                continue
        json_count += 1
        if not isinstance(record, Mapping):
            continue
        event_count += 1
        event_type = _map_event_type(record)
        if event_type == "thread.started":
            thread_started_count += 1
            tid = record.get("thread_id", record.get("threadId", record.get("id")))
            if tid is not None and str(tid).strip() and str(tid).strip() not in thread_ids:
                thread_ids.append(str(tid).strip())

        for nested in _iter_maps(record):
            nested_type = _map_event_type(nested)
            for key in ("thread_id", "threadId"):
                tid = nested.get(key)
                if tid is not None and str(tid).strip() and str(tid).strip() not in thread_ids:
                    thread_ids.append(str(tid).strip())
            if nested_type == "thread.started" and nested is not record:
                thread_started_count += 1
                tid = nested.get("thread_id", nested.get("threadId", nested.get("id")))
                if tid is not None and str(tid).strip() and str(tid).strip() not in thread_ids:
                    thread_ids.append(str(tid).strip())
            if _is_image_generation_map(nested):
                for item_id in _candidate_item_ids(nested):
                    if item_id not in image_item_ids:
                        image_item_ids.append(item_id)
            native_paths.extend(_extract_paths(nested))

        if event_type in {
            "thread.completed",
            "thread.finished",
            "thread.failed",
            "turn.completed",
            "turn.failed",
            "item.completed",
        }:
            completed = True

    thread_files = _snapshot_files(root)
    existing_norm = {os.path.normcase(str(Path(p).resolve())) for p in (pre_existing_files or ())}
    new_files = [
        p for p in thread_files if os.path.normcase(str(Path(p).resolve())) not in existing_norm
    ] if pre_existing_files is not None else []
    native_paths = _ordered_unique(native_paths)
    image_paths = _ordered_unique(
        [p for p in native_paths if Path(p.replace("\\", "/")).suffix.lower() in _IMAGE_SUFFIXES]
        + [p for p in new_files if Path(p).suffix.lower() in _IMAGE_SUFFIXES]
    )
    native_paths = _ordered_unique(native_paths + new_files)

    cross_thread = thread_started_count > 1 or len(thread_ids) > 1
    errors: list[str] = []
    warnings: list[str] = []
    if cross_thread:
        errors.append("检测到多个 thread.started 事件或跨线程 thread_id")
    if len(image_item_ids) != 4:
        warnings.append(f"预期 4 个独立生图 item_id，实际识别到 {len(image_item_ids)} 个")
    if not thread_ids:
        warnings.append("JSONL 流中未发现 thread.started thread_id")

    return CodexConversationTrace(
        thread_id=thread_ids[0] if thread_ids else None,
        thread_ids=thread_ids,
        thread_started_count=thread_started_count,
        image_item_ids=image_item_ids,
        image_paths=image_paths,
        native_paths=native_paths,
        new_files=new_files,
        thread_files=thread_files,
        json_line_count=json_count,
        non_json_line_count=non_json_count,
        line_count=line_count,
        event_count=event_count,
        cross_thread_violation=cross_thread,
        completed=completed,
        errors=errors,
        warnings=warnings,
    )


@dataclass
class CodexNativeRunConfig:
    """单次 Codex Native 会话运行参数。"""

    model: str = DEFAULT_CODEX_MODEL
    timeout_seconds: float = 180.0
    codex_bin: str = "codex"
    sandbox: str = "danger-full-access"
    color: str = "never"
    enable_image_generation: bool = True
    ignore_user_config: bool = True
    skip_git_repo_check: bool = True
    ephemeral: bool = True
    json_events: bool = True

    def __post_init__(self) -> None:
        if not self.model.strip():
            raise ValueError("model 不能为空")
        if float(self.timeout_seconds) <= 0:
            raise ValueError("timeout_seconds 必须为正数")


@dataclass
class CodexConversationResult:
    """单次 Codex Native 会话执行结果与回执指针。"""

    set_id: str
    status: str
    run_dir: str
    trace: CodexConversationTrace
    thread_id: str | None = None
    events_path: str = ""
    last_message_path: str = ""
    command_receipt_path: str = ""
    command: list[str] = field(default_factory=list)
    returncode: int | None = None
    error: str = ""
    uncertain: bool = False
    stdout: str = ""
    stderr: str = ""
    started_at: str = ""
    finished_at: str = ""
    account_alias: str = ""
    quota_exhausted: bool = False
    retry_after_seconds: float | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded" and not self.uncertain


class CodexNativeRunner:
    """单会话 Codex Native CLI 执行器（绝不自动重试超时会话）。"""

    def __init__(self, config: CodexNativeRunConfig | Mapping[str, Any] | None = None) -> None:
        if config is None:
            self.config = CodexNativeRunConfig()
        elif isinstance(config, CodexNativeRunConfig):
            self.config = config
        else:
            self.config = CodexNativeRunConfig(**dict(config))

    def _build_command(
        self,
        run_dir: Path,
        last_message: Path,
        reference_images: Iterable[str | os.PathLike[str]] | None,
    ) -> list[str]:
        cfg = self.config
        cmd = [cfg.codex_bin, "exec"]
        if cfg.ignore_user_config:
            cmd.append("--ignore-user-config")
        if cfg.skip_git_repo_check:
            cmd.append("--skip-git-repo-check")
        if cfg.ephemeral:
            cmd.append("--ephemeral")
        cmd.extend(["--model", cfg.model])
        if cfg.enable_image_generation:
            cmd.extend(["--enable", "image_generation"])
        cmd.extend(["--sandbox", cfg.sandbox, "--color", cfg.color])
        if cfg.json_events:
            cmd.append("--json")
        cmd.extend(["--cd", str(run_dir), "--output-last-message", str(last_message)])
        for ref in reference_images or ():
            cmd.extend(["--image", str(ref)])
        cmd.append("-")
        return cmd

    @staticmethod
    def _write_text(path: Path, value: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")

    def run_single_set(
        self,
        set_id: str,
        prompt_text: str,
        run_dir: str | os.PathLike[str],
        *,
        reference_images: Iterable[str | os.PathLike[str]] | None = None,
        account_lease: CodexAccountLease | CodexAccountRecord | None = None,
        codex_home: str | os.PathLike[str] | None = None,
    ) -> CodexConversationResult:
        """执行单次 stdin Prompt 会话并落盘脱敏回执与 JSONL 事件。"""
        root = Path(run_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        events_path = root / "events.jsonl"
        last_message = root / "last_message.txt"
        receipt_path = root / "command_receipt.json"
        pre_existing = _snapshot_files(root)
        command = self._build_command(root, last_message, reference_images)
        started_at = _utc_now()
        account_alias = str(getattr(account_lease, "alias", "") or "")
        stdout_text = ""
        stderr_text = ""
        returncode: int | None = None
        status = "failed"
        error = ""
        uncertain = False

        runtime_ctx = (
            isolated_account_runtime(account_lease)
            if account_lease is not None
            else nullcontext((Path(codex_home) if codex_home else None, {}))
        )
        with runtime_ctx as (home_path, account_env):
            pin = str(account_env.get(MAGPIE_PIN_ENV, ""))
            env = os.environ.copy()
            if pin:
                if "--ignore-user-config" in command:
                    command.remove("--ignore-user-config")
                model_idx = command.index("--model") + 1
                if not command[model_idx].startswith("codex/"):
                    command[model_idx] = f"codex/{command[model_idx]}"
                for key in _CONFLICTING_ENV_VARS:
                    env.pop(key, None)
            env.update(account_env)
            if home_path is not None:
                env["CODEX_HOME"] = str(home_path)
            try:
                run_kwargs: dict[str, Any] = {
                    "input": str(prompt_text),
                    "text": True,
                    "capture_output": True,
                    "timeout": self.config.timeout_seconds,
                    "cwd": str(root),
                    "env": env,
                }
                if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
                    run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
                if _windows_shell_required(command):
                    run_kwargs["shell"] = True
                completed = subprocess.run(command, **run_kwargs)
                stdout_text = _safe_output(getattr(completed, "stdout", ""), pin)
                stderr_text = _safe_output(getattr(completed, "stderr", ""), pin)
                returncode = int(getattr(completed, "returncode", 0))
                status = "succeeded" if returncode == 0 else "failed"
                if returncode != 0:
                    error = f"codex 退出码异常: {returncode}"
            except subprocess.TimeoutExpired as exc:
                stdout_text = _safe_output(getattr(exc, "stdout", ""), pin)
                stderr_text = _safe_output(getattr(exc, "stderr", ""), pin)
                status = "uncertain"
                uncertain = True
                error = f"codex 会话超时（{self.config.timeout_seconds:g}s），已标记 uncertain 禁止自动重放"
            except FileNotFoundError as exc:
                status = "failed"
                error = f"codex 可执行文件不可用: {exc.filename or self.config.codex_bin}"
            except Exception as exc:
                status = "failed"
                error = f"codex 调用失败: {type(exc).__name__}: {_safe_output(exc, pin)}"

        quota = parse_quota_exhaustion(f"{stdout_text}\n{stderr_text}\n{error}")
        if quota.quota_exhausted:
            status = "failed"
            uncertain = False
            error = "Codex account quota exhausted (429 usage_limit_reached)"

        self._write_text(events_path, stdout_text)
        if stderr_text:
            self._write_text(root / "stderr.log", stderr_text)
        trace = parse_codex_jsonl_stream(
            stdout_text.splitlines(),
            thread_dir=root,
            pre_existing_files=pre_existing,
        )
        if trace.cross_thread_violation and status == "succeeded":
            status = "failed"
            error = "检测到跨线程污染（cross_thread_violation）"

        finished_at = _utc_now()
        receipt = {
            "set_id": str(set_id),
            "started_at": started_at,
            "finished_at": finished_at,
            "command": _sanitized_command(command),
            "model": self.config.model,
            "topology": CODEX_NATIVE_TOPOLOGY,
            "timeout_seconds": self.config.timeout_seconds,
            "automatic_retry": False,
            "returncode": returncode,
            "status": status,
            "uncertain": uncertain,
            "error": error,
            "thread_id": trace.thread_id,
            "image_item_ids": list(trace.image_item_ids),
            "account_alias": account_alias,
            "quota_exhausted": quota.quota_exhausted,
            "retry_after_seconds": quota.retry_after_seconds,
        }
        self._write_text(receipt_path, json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
        return CodexConversationResult(
            set_id=str(set_id),
            status=status,
            run_dir=str(root),
            trace=trace,
            thread_id=trace.thread_id,
            events_path=str(events_path),
            last_message_path=str(last_message),
            command_receipt_path=str(receipt_path),
            command=_sanitized_command(command),
            returncode=returncode,
            error=error,
            uncertain=uncertain,
            stdout=stdout_text,
            stderr=stderr_text,
            started_at=started_at,
            finished_at=finished_at,
            account_alias=account_alias,
            quota_exhausted=quota.quota_exhausted,
            retry_after_seconds=quota.retry_after_seconds,
        )

    def probe_cli_status(self, codex_bin: str | None = None) -> dict[str, Any]:
        """无凭据泄露地探测本机 Codex CLI 可用性与登录状态。"""
        binary = codex_bin or self.config.codex_bin
        available = False
        logged_in = False
        version_text = ""
        try:
            ver_cmd = [binary, "--version"]
            kwargs: dict[str, Any] = {"text": True, "capture_output": True, "timeout": 30}
            if _windows_shell_required(ver_cmd):
                kwargs["shell"] = True
            version_proc = subprocess.run(ver_cmd, **kwargs)
            version_text = _decode_text(getattr(version_proc, "stdout", "")) or _decode_text(
                getattr(version_proc, "stderr", "")
            )
            available = int(getattr(version_proc, "returncode", 1)) == 0
        except Exception:
            available = False

        if available:
            try:
                login_cmd = [binary, "login", "status"]
                kwargs = {"text": True, "capture_output": True, "timeout": 30}
                if _windows_shell_required(login_cmd):
                    kwargs["shell"] = True
                login_proc = subprocess.run(login_cmd, **kwargs)
                combined = (
                    _decode_text(getattr(login_proc, "stdout", ""))
                    + " "
                    + _decode_text(getattr(login_proc, "stderr", ""))
                ).casefold()
                logged_in = (
                    int(getattr(login_proc, "returncode", 1)) == 0
                    and not any(tok in combined for tok in ("not logged", "logged out", "unauthenticated", "no active"))
                    and any(tok in combined for tok in ("logged in", "authenticated", "active", "true", "yes"))
                )
            except Exception:
                logged_in = False

        cli_version = version_text.strip().splitlines()[0][:256] if version_text.strip() else ""
        return {
            "available": available,
            "logged_in": logged_in,
            "cli_version": cli_version,
            "model": self.config.model,
            "topology": CODEX_NATIVE_TOPOLOGY,
        }


__all__ = [
    "CODEX_NATIVE_TOPOLOGY",
    "DEFAULT_CODEX_MODEL",
    "CodexConversationResult",
    "CodexConversationTrace",
    "CodexNativeRunConfig",
    "CodexNativeRunner",
    "parse_codex_jsonl_stream",
]
