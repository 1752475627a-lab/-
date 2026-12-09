"""平台核心的通用类型（与测试对象类型无关）。

这里只放"任何被测对象都能说清楚"的结构：
- SubjectManifest：被测对象的自描述（它是哪一类、能不能被适配、能观测什么）；
- Turn / Utterance / Invocation / Reply：统一交互协议里的输入与输出；
- Requirement / Check / Evidence：规则是否满足、由谁判定、证据是什么。

具体是哪类软件（代码 / CLI / 网页 / API / 桌面 / 移动）由适配器决定，
核心引擎只认这一组类型，因此新增对象类型不需要改引擎。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

__all__ = [
    "SubjectKind", "ObservationKind", "Turn", "Utterance", "Invocation",
    "Reply", "SubjectManifest", "Verdict", "Finding", "CheckOutcome",
]


SubjectKind = str
"""被测对象大类。核心不枚举死，由适配器注册时给值（chat / code / cli / http / web / desktop / mobile …）。"""

ObservationKind = Literal["text", "action", "artifact", "metric", "exit_code"]
"""一次交互里能被观测到的证据类型：话术、动作/调用、产物、指标、退出码。"""


@dataclass
class Turn:
    """统一的一轮交互：客户/输入说了什么，被测对象回了什么。"""

    role: Literal["input", "reply"]
    content: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Utterance:
    """一条测试输入。对话类对象把它当"客户台词"，代码类对象把它当"用例输入"。"""

    text: str
    label: str | None = None
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Invocation:
    """被观测到的一次动作：调用工具、执行命令、请求接口、点击元素……"""

    name: str
    args: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    kind: str = "action"


@dataclass
class Reply:
    """被测对象的一轮回复（适配器负责把各类对象的输出归一到这里）。"""

    content: str
    observations: dict[ObservationKind, Any] = field(default_factory=dict)
    invocations: list[Invocation] = field(default_factory=list)
    structured: dict[str, Any] | None = None
    usage: dict[str, int] = field(default_factory=dict)


@dataclass
class RunRecord:
    """一个用例跑完之后留下的全部证据（判定只看它）。"""

    case_id: str
    turns: list[Turn] = field(default_factory=list)
    observations: dict[str, Any] = field(default_factory=dict)
    invocations: list[Invocation] = field(default_factory=list)

    def inputs(self) -> list[Turn]:
        return [t for t in self.turns if t.role == "input"]

    def replies(self) -> list[Turn]:
        return [t for t in self.turns if t.role == "reply"]

    def has_invocation(self, name: str) -> bool:
        return any(i.name == name for i in self.invocations)


@dataclass
class SubjectManifest:
    """被测对象自描述：核心据此决定"能不能测、能测什么"。"""

    subject_id: str
    kind: SubjectKind
    name: str = ""
    adapter: str = ""
    observable: list[str] = field(default_factory=list)
    # 不在首版覆盖里的能力（数据库 / 性能 / 安全 …）在这里显式声明"未支持"，
    # 而不是装作支持。核心会把它们原样带进报告。
    unsupported: list[str] = field(default_factory=list)
    notes: str = ""


@dataclass
class Verdict:
    """单次判定结论。"""

    status: Literal["pass", "fail", "skipped", "error"]
    decided_by: Literal["deterministic", "heuristic", "llm"] = "deterministic"
    rule_id: str = ""
    message: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class Finding:
    """一条违规（证据报告的最小单元）。"""

    rule_id: str
    case_id: str
    checker: str
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class CheckOutcome:
    """一个用例的判定结果：过没过 + 违规清单。"""

    case_id: str
    passed: bool
    findings: list[Finding] = field(default_factory=list)
    verdicts: list[Verdict] = field(default_factory=list)
