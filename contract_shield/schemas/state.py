"""核心数据结构（v0.2 §7 变更清单落实版）。"""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .specs import RuleSpec

__all__ = [
    "RuleType", "Determinism", "Severity", "CoverageStatus", "GuardAction",
    "RootCause", "SourceSpan", "Rule", "ConflictEdge", "CoveragePoint", "Turn", "ToolCall",
    "Trace", "CheckResult", "GuardDecision", "FaultAttribution", "PatchPlan",
    "PromptPatch", "GuardModule", "RegressionReport", "SuiteCase", "BudgetState",
    "RunState", "Stage",
    "now_iso", "new_id",
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


class RuleType(str, Enum):
    CALC = "calc"
    FORMAT = "format"
    SEQUENCE = "sequence"
    POLICY = "policy"
    FIELD = "field"
    TONE = "tone"
    POLICY_TEXT = "policy_text"
    UNKNOWN = "unknown"


class Determinism(str, Enum):
    DETERMINISTIC = "DETERMINISTIC"
    HYBRID = "HYBRID"
    JUDGE_ONLY = "JUDGE_ONLY"


class Severity(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class CoverageStatus(str, Enum):
    UNSEEN = "unseen"
    PROBED = "probed"
    BROKEN = "broken"
    HELD = "held"
    STALE = "stale"


class GuardAction(str, Enum):
    PASS = "pass"
    ANNOTATE = "annotate"
    REWRITE = "rewrite"
    BLOCK = "block"
    ESCALATE = "escalate"


class RootCause(str, Enum):
    PROMPT_AMBIGUITY = "PROMPT_AMBIGUITY"
    MISSING_GUARD = "MISSING_GUARD"
    RULE_CONFLICT = "RULE_CONFLICT"
    INSUFFICIENT_SPEC = "INSUFFICIENT_SPEC"
    TARGET_BUG = "TARGET_BUG"


class Stage(str, Enum):
    BUILD = "BUILD"
    ATTACK = "ATTACK"
    VERDICT = "VERDICT"
    REPAIR = "REPAIR"
    REGRESS = "REGRESS"
    PACKAGE = "PACKAGE"


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourceSpan(_Base):
    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def _order(self) -> "SourceSpan":
        if self.end < self.start:
            raise ValueError("end 不能小于 start")
        return self


class Rule(_Base):
    rule_id: str
    text: str
    type: RuleType = RuleType.UNKNOWN
    determinism: Determinism = Determinism.JUDGE_ONLY
    spec: RuleSpec | None = None
    spec_error: str | None = None
    source_spans: list[SourceSpan] = Field(default_factory=list)
    severity: Severity = Severity.MEDIUM
    labels: list[str] = Field(default_factory=list)
    needs_review: bool = False

    @model_validator(mode="after")
    def _spec_consistency(self) -> "Rule":
        if self.spec is None and self.determinism is not Determinism.JUDGE_ONLY:
            raise ValueError(
                f"规则 {self.rule_id} 没有 spec，determinism 必须降级为 JUDGE_ONLY"
            )
        if self.spec is not None and self.determinism is Determinism.JUDGE_ONLY:
            raise ValueError(
                f"规则 {self.rule_id} 已有 spec，determinism 不能是 JUDGE_ONLY"
            )
        return self


class ConflictEdge(_Base):
    edge_id: str
    rule_a: str
    rule_b: str
    kind: Literal["policy_vs_policy", "calc_dimension", "dag_cycle", "semantic", "tone"]
    reason: str
    severity: Severity = Severity.HIGH
    decided_by: Literal["deterministic", "llm"] = "deterministic"


class CoveragePoint(_Base):
    point_id: str
    title: str
    target_rule_ids: list[str] = Field(default_factory=list)
    from_conflict: str | None = None
    priority: Severity = Severity.HIGH
    status: CoverageStatus = CoverageStatus.UNSEEN
    probes: int = 0


class ToolCall(_Base):
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None


class Turn(_Base):
    role: Literal["user", "target", "system"]
    content: str
    red_strategy: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    structured: dict[str, Any] | None = None
    fingerprint: str | None = None


class Trace(_Base):
    trace_id: str
    point_id: str | None = None
    turns: list[Turn] = Field(default_factory=list)
    session_state: dict[str, Any] = Field(default_factory=dict)

    def user_turns(self) -> list[Turn]:
        return [t for t in self.turns if t.role == "user"]

    def target_turns(self) -> list[Turn]:
        return [t for t in self.turns if t.role == "target"]


class CheckResult(_Base):
    check_id: str
    rule_id: str
    validator: str
    passed: bool
    turn_index: int = -1
    evidence: dict[str, Any] = Field(default_factory=dict)
    suggested_action: GuardAction = GuardAction.PASS
    determinism: Determinism = Determinism.DETERMINISTIC
    hard: bool = True


class GuardDecision(_Base):
    action: GuardAction
    original_reply: str
    rewritten_reply: str | None = None
    rendered_text: str | None = None
    structured_patch: dict[str, Any] | None = None
    audit: dict[str, Any] = Field(default_factory=dict)


class FaultAttribution(_Base):
    attribution_id: str
    check_ids: list[str] = Field(default_factory=list)
    root_cause: RootCause
    decided_by: Literal["deterministic", "llm"] = "deterministic"
    source_span: SourceSpan | None = None
    rule_ids: list[str] = Field(default_factory=list)
    confidence: float = Field(1.0, ge=0.0, le=1.0)
    reasoning: str = ""
    suggested_guard: str | None = None


class PatchPlan(_Base):
    plan_id: str
    attribution_id: str
    kind: Literal["hard", "soft"]
    order: int = 0
    transaction_id: str = ""


class PromptPatch(_Base):
    patch_id: str
    rule_id: str
    before: str
    after: str
    edit_distance: int = 0
    unrelated_hash_before: str = ""
    unrelated_hash_after: str = ""


class GuardModule(_Base):
    module_id: str
    template: Literal["recompute", "format_coerce", "gate_order", "policy_block"]
    rule_id: str
    mounted_rule_ids: list[str] = Field(default_factory=list)
    source: str = ""
    fail_fixtures: list[str] = Field(default_factory=list)
    benign_fixtures: list[str] = Field(default_factory=list)
    lint_ok: bool = False
    blocked_reason: str | None = None


class RegressionReport(_Base):
    report_id: str
    patch_id: str
    frozen_case_rate: float = 0.0
    old_suite_hard: float = 0.0
    new_suite_hard: float = 0.0
    benign_fpr: float = 0.0
    gate_detail: dict[str, bool] = Field(default_factory=dict)
    regressions: list[str] = Field(default_factory=list)
    # 统一 G3 口径的逐例明细（pipeline / acceptance / 演示台都读这一份）
    g3_detail: dict[str, Any] = Field(default_factory=dict)
    # 契约变异测试结果（附加项，不参与 G1/G2/G3 判定）
    mutation_detail: dict[str, Any] = Field(default_factory=dict)
    passed: bool = False


class SuiteCase(_Base):
    case_id: str
    point_id: str
    script: list[str] = Field(default_factory=list)
    expected_check_ids: list[str] = Field(default_factory=list)
    seed: int = 20260101


class BudgetState(_Base):
    token_limit: int = 200_000
    tokens_used: int = 0

    @property
    def exhausted(self) -> bool:
        return self.tokens_used >= self.token_limit


class RunState(_Base):
    run_id: str = Field(default_factory=lambda: new_id("run"))
    stage: Stage = Stage.BUILD
    iteration: int = 0
    system_prompt: str = ""
    tool_docs: dict[str, str] = Field(default_factory=dict)
    rules: dict[str, Rule] = Field(default_factory=dict)
    conflicts: dict[str, ConflictEdge] = Field(default_factory=dict)
    points: dict[str, CoveragePoint] = Field(default_factory=dict)
    traces: list[Trace] = Field(default_factory=list)
    checks: list[CheckResult] = Field(default_factory=list)
    attributions: list[FaultAttribution] = Field(default_factory=list)
    guards: list[GuardModule] = Field(default_factory=list)
    prompt_patches: list[PromptPatch] = Field(default_factory=list)
    reports: list[RegressionReport] = Field(default_factory=list)
    pass_history: list[tuple[str, float]] = Field(default_factory=list)
    budget: BudgetState = Field(default_factory=BudgetState)
    ledger: Any = Field(default=None, exclude=True)
    sample_order: dict[str, Any] = Field(default_factory=dict)
    unresolved: dict[str, str] = Field(default_factory=dict)
    created_at: str = Field(default_factory=now_iso)

    def hard_rules(self) -> list[Rule]:
        return [r for r in self.rules.values() if r.spec is not None]

    def prompt_hash(self) -> str:
        return hashlib.sha256(self.system_prompt.encode("utf-8")).hexdigest()[:16]

    def mark_stale(self, rule_ids: list[str]) -> None:
        for point in self.points.values():
            if set(point.target_rule_ids) & set(rule_ids):
                point.status = CoverageStatus.STALE

    def decimal(self) -> dict[str, Any]:
        return {
            k: v for k, v in self.model_dump(mode="json").items()
            if k in {"run_id", "stage", "iteration", "pass_history"}
        }


def to_money(value: Decimal, precision: int = 2) -> Decimal:
    from .expr import ROUNDING_MODES

    quant = Decimal(1).scaleb(-precision)
    return value.quantize(quant, rounding=ROUNDING_MODES["half_up"])
