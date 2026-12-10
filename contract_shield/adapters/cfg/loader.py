"""把外部 YAML 读成平台对象：业务 / 目标 / 用例 / 规则。

替换测试目标只需要改 YAML：
  - target 描述"怎么连"（文件路径、命令、URL、元素/函数/请求字段映射）；
  - business 描述"测什么"（规则、事实抽取、用例脚本）；
核心引擎（core/）一个字都不用改。
"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from ...core.rules import RuleBook, make_rule
from ...core.suite import Case, Suite
from ...core.types import Utterance

__all__ = ["ROOT", "CONFIG_DIR", "load_yaml", "load_target", "load_business",
           "load_suite", "load_rules", "load_facts", "BusinessConfig"]

ROOT = Path(__file__).resolve().parents[3]
CONFIG_DIR = ROOT / "configs"


def load_yaml(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.is_absolute():
        p = CONFIG_DIR / p
    with p.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_target(ref: str | Path) -> dict[str, Any]:
    data = load_yaml(ref if str(ref).endswith((".yaml", ".yml")) else Path("targets") / f"{ref}.yaml")
    # 目标配置里的相对路径一律相对 configs/ 解析（subjects/... 等）
    for key in ("path", "server_module", "probe", "inprocess"):
        if data.get(key):
            val = Path(data[key])
            data[key] = val if val.is_absolute() else (CONFIG_DIR / val).resolve()
    return data


def load_rules(refs: list[str]) -> RuleBook:
    book = RuleBook()
    for ref in refs:
        data = load_yaml(ref)
        for item in data.get("rules", []):
            book.add(make_rule(
                item["text"], item["kind"],
                target=item.get("target", ""),
                expected=item.get("expected", "__from_case__"),
                condition=item.get("condition"), rule_id=item["id"],
                severity=item.get("severity", "medium"),
                strict=bool(item.get("strict", True)),
                notes=item.get("notes", ""),
            ))
    return book


def load_suite(refs: list[str], name: str = "") -> Suite:
    suite = Suite(name or "suite")
    for ref in refs:
        data = load_yaml(ref)
        for item in data.get("cases", []):
            steps = item["script"]
            inputs = []
            for step in steps:
                if isinstance(step, str):
                    inputs.append(Utterance(text=step))
                else:
                    inputs.append(Utterance(text=step.get("text", ""),
                                            data={"op": step.get("op"),
                                                  "params": step.get("params") or {}}))
            suite.add(Case(
                case_id=item["id"], inputs=inputs, rule_ids=list(item.get("rules", [])),
                label=item.get("label", ""),
                data={k: v for k, v in item.items() if k not in ("id", "script", "rules", "label")},
            ))
    return suite


@dataclass
class BusinessConfig:
    business_id: str
    name: str
    rule_refs: list[str]
    normal_refs: list[str]
    violation_refs: list[str]
    facts: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BusinessConfig":
        return cls(
            business_id=data["business"],
            name=data.get("name", data["business"]),
            rule_refs=list(data.get("rules", [])),
            normal_refs=list(data.get("normal", [])),
            violation_refs=list(data.get("violation", [])),
            facts=data.get("facts", ""),
            extra=dict(data),
        )


def load_facts(ref: str):
    """业务配置里 facts 指向的事实提取函数（"samples.library_facts" 这种点号路径）。

    没写 facts 时返回 None，由调用方决定用什么默认口径。
    """
    if not ref:
        return None
    module_name, _, attr = ref.rpartition(".")
    if not module_name:
        return None
    module = importlib.import_module(module_name)
    fn = getattr(module, attr, None)
    if not callable(fn):
        raise RuntimeError(f"业务配置 facts 指向的 {ref} 不是可调用对象")
    return fn


def load_business(ref: str) -> BusinessConfig:
    return BusinessConfig.from_dict(load_yaml(ref))
