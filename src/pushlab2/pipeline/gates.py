"""Gate 0 风险分级摘要与外发确认门禁（Layer 5）。

职责：
- 汇总批次范围（品类、语言、变现模式、套数 10–20）、供应商路径、几何模式、
  最大 POST 预算（``set_count * max_calls_per_set``）、多样性指标与生图前自动修复次数；
- 当 ``manual_prompt_review=True`` 或未显式确认 ``confirm_gate0=True`` 时抛出
  ``WaitingHumanError``（退出码 ``10``）；
- 当 L1 与自动修复均已通过且 ``manual_prompt_review=False`` 时允许确认后自动放行。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pushlab2.core.contracts import Gate0Summary, utc_now_iso
from pushlab2.core.errors import WaitingHumanError

RiskTier = Literal["low", "medium", "high"]


@dataclass(frozen=True, slots=True)
class Gate0Evaluation:
    """Gate 0 评估结果（封装契约 ``Gate0Summary`` 与前端展示摘要）。"""

    summary: Gate0Summary
    monetization_mode: str
    geometry_mode: str
    max_calls_per_set: int
    max_total_posts: int
    diversity_passed: bool
    min_pairwise_hamming: int
    max_headline_jaccard: float
    auto_repair_count: int
    manual_prompt_review: bool
    requires_confirmation: bool
    auto_proceed_allowed: bool

    def to_dict(self) -> dict[str, Any]:
        """导出兼容 ``Gate0Summary`` 与 WebUI 展示层的 JSON 字典。"""
        base = self.summary.model_dump(mode="json")
        base.update(
            {
                "monetization_mode": self.monetization_mode,
                "geometry_mode": self.geometry_mode,
                "max_calls_per_set": self.max_calls_per_set,
                "max_total_posts": self.max_total_posts,
                "diversity_metrics": {
                    "passed": self.diversity_passed,
                    "min_pairwise_hamming": self.min_pairwise_hamming,
                    "max_headline_jaccard": self.max_headline_jaccard,
                },
                "diversity_passed": self.diversity_passed,
                "auto_repair_count": self.auto_repair_count,
                "manual_prompt_review": self.manual_prompt_review,
                "requires_confirmation": self.requires_confirmation,
                "auto_proceed_allowed": self.auto_proceed_allowed,
            }
        )
        return base


def _compute_risk_tier(
    *,
    set_count: int,
    geometry_mode: str,
    diversity_passed: bool,
    manual_prompt_review: bool,
) -> RiskTier:
    if manual_prompt_review or not diversity_passed or geometry_mode == "probe_pending":
        return "high"
    if set_count <= 4:
        return "low"
    return "medium"


def build_gate0_evaluation(
    *,
    batch_id: str,
    category_id: str,
    language_code: str,
    monetization_mode: str,
    set_count: int,
    provider_id: str,
    geometry_mode: str,
    max_calls_per_set: int,
    diversity_report: Mapping[str, Any] | Any | None = None,
    auto_repair_count: int = 0,
    manual_prompt_review: bool = False,
    status: Literal["pending", "approved", "rejected", "skipped"] = "pending",
    approved_by: str = "",
    approved_at: str = "",
) -> Gate0Evaluation:
    """根据批次元数据与 L1 多样性报告构建 ``Gate0Evaluation``。"""
    if isinstance(diversity_report, Mapping):
        diversity_passed = bool(diversity_report.get("passed", True))
        min_hamming = int(diversity_report.get("min_pairwise_hamming", 0))
        max_jaccard = float(diversity_report.get("max_headline_jaccard", 0.0))
    elif diversity_report is not None:
        diversity_passed = bool(getattr(diversity_report, "passed", True))
        min_hamming = int(getattr(diversity_report, "min_pairwise_hamming", 0))
        max_jaccard = float(getattr(diversity_report, "max_headline_jaccard", 0.0))
    else:
        diversity_passed = True
        min_hamming = 6
        max_jaccard = 0.0

    max_total_posts = max(0, int(set_count) * int(max_calls_per_set))
    risk_tier = _compute_risk_tier(
        set_count=set_count,
        geometry_mode=geometry_mode,
        diversity_passed=diversity_passed,
        manual_prompt_review=manual_prompt_review,
    )

    reasons: list[str] = [
        f"外发预算上限: {set_count} 套 × {max_calls_per_set} POST/套 = {max_total_posts} POST",
        f"几何模式: {geometry_mode}",
    ]
    if auto_repair_count > 0:
        reasons.append(f"生图前已完成 {auto_repair_count} 次 L1 自动修复")
    if not diversity_passed:
        reasons.append("多样性 L1 报告存在未解决告警，建议复核")
    if geometry_mode == "probe_pending":
        reasons.append("引擎处于 probe_pending 状态，须先完成自定义尺寸探测")
    if manual_prompt_review:
        reasons.append("已开启 manual_prompt_review，暂停等待人工审阅提示词")

    auto_proceed_allowed = diversity_passed and not manual_prompt_review and geometry_mode != "probe_pending"

    summary = Gate0Summary(
        batch_id=batch_id,
        risk_tier=risk_tier,
        status=status,
        provider_id=provider_id,
        estimated_calls=max_total_posts,
        category_id=category_id,
        language_code=language_code.upper(),
        set_count=max(1, int(set_count)),
        reasons=tuple(reasons),
        approved_by=approved_by,
        approved_at=approved_at,
    )
    return Gate0Evaluation(
        summary=summary,
        monetization_mode=monetization_mode,
        geometry_mode=geometry_mode,
        max_calls_per_set=int(max_calls_per_set),
        max_total_posts=max_total_posts,
        diversity_passed=diversity_passed,
        min_pairwise_hamming=min_hamming,
        max_headline_jaccard=round(max_jaccard, 4),
        auto_repair_count=int(auto_repair_count),
        manual_prompt_review=bool(manual_prompt_review),
        requires_confirmation=True,
        auto_proceed_allowed=auto_proceed_allowed,
    )


def enforce_gate0(
    evaluation: Gate0Evaluation,
    *,
    confirm_gate0: bool = False,
    manual_prompt_review: bool = False,
    actor: str = "operator",
) -> Gate0Summary:
    """在发起任何付费生图 POST 前强制执行 Gate 0 门禁检查。"""
    gate_payload = evaluation.to_dict()
    if manual_prompt_review or evaluation.manual_prompt_review:
        raise WaitingHumanError(
            "Gate 0 暂停：已启用 manual_prompt_review，请先审阅提示词后再次确认派发",
            details={"gate0": gate_payload, "reason": "manual_prompt_review"},
        )
    if not confirm_gate0:
        raise WaitingHumanError(
            f"Gate 0 拦截：发起 {evaluation.max_total_posts} 次生图调用前必须显式确认 confirm_gate0=True",
            details={"gate0": gate_payload, "reason": "confirmation_required"},
        )
    return evaluation.summary.model_copy(
        update={
            "status": "approved",
            "approved_by": actor,
            "approved_at": utc_now_iso(),
        }
    )


__all__ = [
    "Gate0Evaluation",
    "RiskTier",
    "build_gate0_evaluation",
    "enforce_gate0",
]
