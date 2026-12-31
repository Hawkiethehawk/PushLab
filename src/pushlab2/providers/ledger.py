"""``DispatchLedger`` 外发调用防重放与单套上限守卫（Layer 3）。

封装 ``storage.repos.DispatchLedgerRepo``：
- 严格执行 ``<= 4 POST/set`` 单套调用上限；
- 必须先 ``reserve`` 占位，再发送远端请求；
- 状态模型对外统一为 ``PLANNED`` -> ``RESERVED`` -> ``SUBMITTED`` -> ``SUCCEEDED | FAILED | UNKNOWN``；
- 一旦离开 ``PLANNED`` 状态，永久禁止重放，超时或中断严格记为 ``UNKNOWN``。
"""

from __future__ import annotations

from typing import Any

from pushlab2.core.errors import ValidationBlockedError
from pushlab2.storage.repos import DispatchLedgerRepo

MAX_POSTS_PER_SET = 4


class LedgerStatus:
    """账本逻辑状态常量（兼容底层 SQLite 枚举字符串）。"""

    PLANNED = "planned"
    RESERVED = "reserved"
    SUBMITTED = "submitted"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


_DB_TO_LOGICAL_STATUS: dict[str, str] = {
    "planned": LedgerStatus.PLANNED,
    "reserved": LedgerStatus.RESERVED,
    "submitted": LedgerStatus.SUBMITTED,
    "succeeded": LedgerStatus.SUCCEEDED,
    "failed": LedgerStatus.FAILED,
    "uncertain": LedgerStatus.UNKNOWN,
    "unknown": LedgerStatus.UNKNOWN,
}


def normalize_ledger_status(raw_status: str | None) -> str:
    """将底层存储状态映射为规范逻辑状态。"""
    if not raw_status:
        return LedgerStatus.PLANNED
    return _DB_TO_LOGICAL_STATUS.get(raw_status.strip().lower(), raw_status.strip().upper())


class DispatchLedger:
    """防重放、限额的外发调用账本封装。"""

    def __init__(self, repo: DispatchLedgerRepo, *, max_calls_per_set: int = MAX_POSTS_PER_SET) -> None:
        if not (1 <= max_calls_per_set <= MAX_POSTS_PER_SET):
            raise ValidationBlockedError(
                f"max_calls_per_set 必须位于 [1, {MAX_POSTS_PER_SET}]，当前值: {max_calls_per_set}"
            )
        self._repo = repo
        self.max_calls_per_set = max_calls_per_set

    def get_entry(self, run_id: str, intent_id: str, spec_key: str) -> dict[str, Any] | None:
        return self._repo.get_entry(run_id, intent_id, spec_key)

    def get_status(self, run_id: str, intent_id: str, spec_key: str) -> str:
        entry = self._repo.get_entry(run_id, intent_id, spec_key)
        if entry is None:
            return LedgerStatus.PLANNED
        return normalize_ledger_status(str(entry.get("status", "")))

    def count_for_intent(self, run_id: str, intent_id: str) -> int:
        return self._repo.count_for_intent(run_id, intent_id)

    def list_for_run(self, run_id: str) -> list[dict[str, Any]]:
        return self._repo.list_for_run(run_id)

    def reserve(
        self,
        *,
        run_id: str,
        intent_id: str,
        spec_key: str,
        provider_id: str,
        request_fingerprint: str = "",
    ) -> int:
        """在发起任何 HTTP POST 之前原子占位。

        拒绝重放任何已离开 ``PLANNED`` 状态的槽位，且拒绝超过 ``max_calls_per_set`` 的调用。
        """
        existing = self._repo.get_entry(run_id, intent_id, spec_key)
        if existing is not None:
            current = normalize_ledger_status(str(existing.get("status", "")))
            if current != LedgerStatus.PLANNED:
                raise ValidationBlockedError(
                    f"DispatchLedger 防重放阻断：({run_id}, {intent_id}, {spec_key}) 状态为 {current}，禁止再次派发",
                    details={
                        "run_id": run_id,
                        "intent_id": intent_id,
                        "spec_key": spec_key,
                        "status": current,
                    },
                )

        current_count = self._repo.count_for_intent(run_id, intent_id)
        if current_count >= self.max_calls_per_set:
            raise ValidationBlockedError(
                f"DispatchLedger 单套限额阻断：({run_id}, {intent_id}) 已占位 {current_count} 次，上限 {self.max_calls_per_set} 次",
                details={
                    "run_id": run_id,
                    "intent_id": intent_id,
                    "spec_key": spec_key,
                    "current_count": current_count,
                    "max_calls_per_set": self.max_calls_per_set,
                },
            )

        return self._repo.reserve(
            run_id=run_id,
            intent_id=intent_id,
            spec_key=spec_key,
            provider_id=provider_id,
            request_fingerprint=request_fingerprint,
        )

    def mark_submitted(self, ledger_id: int, *, remote_request_id: str = "") -> None:
        self._repo.mark_submitted(ledger_id, remote_request_id=remote_request_id)

    def mark_succeeded(
        self,
        ledger_id: int,
        *,
        remote_request_id: str = "",
        http_status: int | None = 200,
    ) -> None:
        self._repo.mark_succeeded(
            ledger_id,
            remote_request_id=remote_request_id,
            http_status=http_status,
        )

    def mark_failed(
        self,
        ledger_id: int,
        *,
        error_message: str,
        http_status: int | None = None,
    ) -> None:
        self._repo.mark_failed(
            ledger_id,
            error_message=error_message,
            http_status=http_status,
        )

    def mark_unknown(self, ledger_id: int, *, error_message: str) -> None:
        """超时或传输中断时记录为 ``UNKNOWN``（底层存储为 ``uncertain``），严禁自动重试。"""
        self._repo.mark_uncertain(ledger_id, error_message=error_message)
