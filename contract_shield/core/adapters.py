"""适配器协议与注册表（新增对象类型不改核心引擎的入口）。

一个适配器只需要回答四个问题：
1. describe()  -> SubjectManifest：我是哪类对象、我能被观测到什么、哪些能力我还不支持；
2. reset(seed) -> 回到确定的初始状态（每个用例一份干净会话）；
3. act(input)-> Reply：执行一次输入，并把观测归一成 Reply（话术 / 动作 / 产物 / 指标 / 退出码）；
4. record(case, inputs) -> RunRecord：给出这个用例留下的完整证据（默认由协议实现）。

核心只通过这份协议跟被测对象打交道；因此"再加一类对象"= 再注册一个适配器，
而不是去改规则管理、执行、判定、报告或回归复测里的任何一行。
"""

from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable

from .types import Invocation, Reply, RunRecord, SubjectManifest, Turn, Utterance

__all__ = ["SubjectAdapter", "AdapterRegistry", "DEFAULT_REGISTRY", "register_adapter",
           "RecordingAdapter"]


@runtime_checkable
class SubjectAdapter(Protocol):
    name: str

    def describe(self) -> SubjectManifest: ...

    def reset(self, seed: int = 0) -> None: ...

    def act(self, item: Utterance) -> Reply: ...

    def snapshot(self) -> dict[str, Any]: ...


class RecordingAdapter:
    """适配器基类：把交互过程记成 RunRecord，子类只需实现 act/reset/describe。

    平台里的"执行"与"证据"因此是同一件事，判定器只读 RunRecord，
    不会出现"判定去看适配器内部状态"的隐式耦合。
    """

    name = "recording_adapter"

    def __init__(self, seed: int = 0):
        self.seed = seed
        self.turns: list[Turn] = []
        self.invocations: list[Invocation] = []
        self.observations: dict[str, Any] = {}
        self.reset(seed)

    def describe(self) -> SubjectManifest:  # pragma: no cover - 子类必须实现
        raise NotImplementedError

    def reset(self, seed: int = 0) -> None:
        self.seed = seed
        self.turns = []
        self.invocations = []
        self.observations = {}

    def act(self, item: Utterance) -> Reply:  # pragma: no cover - 子类必须实现
        raise NotImplementedError

    def snapshot(self) -> dict[str, Any]:
        return {"seed": self.seed, "observations": dict(self.observations)}

    def run(self, case_id: str, inputs: list[Utterance]) -> RunRecord:
        """跑一个用例：逐条输入 act()，把回复与观测累积成证据。"""
        self.reset(self.seed)
        hook = getattr(self, "case_start", None)
        if callable(hook):
            hook()
        record = RunRecord(case_id=case_id)
        for item in inputs:
            record.turns.append(Turn(role="input", content=item.text,
                                     data={"label": item.label, **(item.data or {})}))
            reply = self.act(item)
            record.turns.append(Turn(role="reply", content=reply.content,
                                     data={"structured": reply.structured,
                                           "observations": reply.observations}))
            record.invocations.extend(reply.invocations)
            for key, value in reply.observations.items():
                prev = record.observations.get(key)
                if isinstance(value, dict) and isinstance(prev, dict):
                    prev.update(value)
                elif isinstance(value, dict):
                    record.observations[key] = dict(value)
                elif isinstance(value, list) and isinstance(prev, list):
                    prev.extend(value)
                elif isinstance(value, list):
                    record.observations[key] = list(value)
                else:
                    # 标量覆盖：后一次操作的观测就是最新的观测
                    record.observations[key] = value
        return record


class AdapterRegistry:
    """按对象大类注册适配器工厂：工厂(spec) -> SubjectAdapter。"""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[[dict[str, Any]], SubjectAdapter]] = {}
        self._manifests: dict[str, SubjectManifest] = {}

    def register(self, kind: str, factory: Callable[[dict[str, Any]], SubjectAdapter],
                 manifest: SubjectManifest | None = None, *,
                 override: bool = False) -> None:
        if kind in self._factories and not override:
            raise ValueError(f"对象类型 {kind} 已注册，如要替换请显式 override=True")
        self._factories[kind] = factory
        if manifest is not None:
            self._manifests[kind] = manifest

    def kinds(self) -> list[str]:
        return sorted(self._factories)

    def manifest(self, kind: str) -> SubjectManifest:
        if kind not in self._manifests:
            adapter = self.build(kind)
            self._manifests[kind] = adapter.describe()
        return self._manifests[kind]

    def build(self, kind: str, spec: dict[str, Any] | None = None,
              seed: int = 0) -> SubjectAdapter:
        if kind not in self._factories:
            raise KeyError(f"未注册的对象类型：{kind}（已注册：{self.kinds()}）")
        adapter = self._factories[kind](spec or {})
        if hasattr(adapter, "seed"):
            adapter.seed = seed
        if hasattr(adapter, "spec") and isinstance(spec, dict):
            adapter.spec = dict(spec)
            if hasattr(adapter, "fixed"):
                adapter.fixed = bool(spec.get("fixed", False))
        # 注册即用：构建时就登记 manifest，平台打印"已注册对象"时不需要工厂有副作用
        if kind not in self._manifests:
            self._manifests[kind] = adapter.describe()
        return adapter


DEFAULT_REGISTRY = AdapterRegistry()


def register_adapter(kind: str, factory: Callable[[dict[str, Any]], SubjectAdapter],
                     manifest: SubjectManifest | None = None, *,
                     override: bool = False) -> None:
    DEFAULT_REGISTRY.register(kind, factory, manifest, override=override)
