"""通用测试平台内核（对象无关）。

对外只暴露：Platform / 类型 / 适配器注册 / 规则与判定器 / 用例套件 / 证据报告。
哪类软件被测由 adapters/ 下的适配器插件决定，核心一行不改。
"""

from .adapters import (DEFAULT_REGISTRY, AdapterRegistry, RecordingAdapter,
                       SubjectAdapter, register_adapter)
from .checkers import register_builtin_checkers
from .platform import (CasePairResult, FactProvider, GateResult, Platform,
                       PlatformReport)
from .rules import (CHECKERS, CheckContext, CheckReport, Condition, RuleBook,
                    RuleEntry, check, make_rule, register_checker)
from .suite import Case, Suite
from .types import (CheckOutcome, Finding, Invocation, Reply, RunRecord, SubjectKind,
                    SubjectManifest, Turn, Utterance, Verdict)

__all__ = [
    "Platform", "PlatformReport", "GateResult", "CasePairResult", "FactProvider",
    "DEFAULT_REGISTRY", "AdapterRegistry", "RecordingAdapter", "SubjectAdapter",
    "register_adapter",
    "register_builtin_checkers", "CHECKERS", "CheckContext", "CheckReport",
    "Condition", "RuleBook", "RuleEntry", "check", "make_rule", "register_checker",
    "Case", "Suite",
    "CheckOutcome", "Finding", "Invocation", "Reply", "RunRecord", "SubjectKind",
    "SubjectManifest", "Turn", "Utterance", "Verdict",
]
