"""PushLab v2 统一异常与退出码定义。"""

from __future__ import annotations

EXIT_OK = 0
EXIT_SYSTEM_ERROR = 1
EXIT_WAITING_HUMAN = 10
EXIT_VALIDATION_BLOCKED = 20
EXIT_UNCERTAIN = 30


class PushLabV2Error(Exception):
    """PushLab v2 基础异常。"""

    exit_code: int = EXIT_SYSTEM_ERROR
    error_code: str = "system_error"

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        details: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if error_code is not None:
            self.error_code = error_code
        self.details: dict[str, object] = dict(details) if details else {}


class ConfigError(PushLabV2Error):
    """YAML 配置或 Schema 校验失败。"""

    exit_code = EXIT_VALIDATION_BLOCKED
    error_code = "config_error"


class VaultError(PushLabV2Error):
    """本地保险库或 DPAPI 凭据读写异常。"""

    exit_code = EXIT_SYSTEM_ERROR
    error_code = "vault_error"


class ValidationBlockedError(PushLabV2Error):
    """前置校验阻断（如不可修复的 L1 违规或重放拦截）。"""

    exit_code = EXIT_VALIDATION_BLOCKED
    error_code = "validation_blocked"


class WaitingHumanError(PushLabV2Error):
    """等待人工确认（如 Gate 0 门禁）。"""

    exit_code = EXIT_WAITING_HUMAN
    error_code = "waiting_human"


class UncertainDispatchError(PushLabV2Error):
    """外发请求状态不确定（网络超时/中断），严禁自动重放。"""

    exit_code = EXIT_UNCERTAIN
    error_code = "uncertain_dispatch"
