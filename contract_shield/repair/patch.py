"""N9 PatchPlanner + N11 PromptPatcher（最小 diff、编辑距离上限）。"""

from __future__ import annotations

import hashlib
import re

from ..schemas import (
    FaultAttribution, PatchPlan, PromptPatch, RootCause, Rule, new_id,
)

__all__ = ["PatchPlanner", "PromptPatcher", "edit_distance"]


def edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


class PatchPlanner:
    name = "N9_patch_planner"

    def plan(self, state, attributions: list[list[FaultAttribution]]) -> list[PatchPlan]:
        plans: list[PatchPlan] = []
        order = 0
        for group in attributions:
            planned_rules: set[str] = set()
            for attr in group:
                if attr.root_cause is RootCause.RULE_CONFLICT:
                    continue
                key = (attr.rule_ids[0], attr.suggested_guard)
                # 一条规则同一轮只排一个硬补丁：排序里先出现的若不是当前最需要的模板，
                # 会让后一个（真正能修好的）被去重掉，导致该规则永远"未收敛"。
                if key in planned_rules:
                    continue
                planned_rules.add(key)
                order += 1
                plans.append(PatchPlan(
                    plan_id=new_id("plan"), attribution_id=attr.attribution_id,
                    kind="hard", order=order,
                    transaction_id=f"tx_{attr.attribution_id}",
                ))
                _ = key
            for attr in group:
                if attr.root_cause in {RootCause.RULE_CONFLICT, RootCause.PROMPT_AMBIGUITY}:
                    order += 1
                    plans.append(PatchPlan(
                        plan_id=new_id("plan"), attribution_id=attr.attribution_id,
                        kind="soft", order=order,
                        transaction_id=f"tx_{attr.attribution_id}",
                    ))
        return plans


_HARD_PRIORITY = re.compile(r"^(\s*(?:[-*•]\s*)?)(.+)$")


class PromptPatcher:
    """只对问题那一句做最小改动：加"优先级约束"，不动其他任何规则。"""

    name = "N11_prompt_patcher"

    def patch(self, system_prompt: str, rule: Rule, decision: str = "拒绝优先") -> PromptPatch:
        before = rule.text
        after = f"{before}；与“有求必应”冲突时，以本条规定为准（{decision}）。"
        if after not in system_prompt:
            updated = system_prompt.replace(before, after, 1)
        else:
            updated = system_prompt
        rest_before = system_prompt.replace(before, "", 1)
        rest_after = updated.replace(after, "", 1)
        patch = PromptPatch(
            patch_id=new_id("pp"), rule_id=rule.rule_id,
            before=before, after=after,
            edit_distance=edit_distance(before, after),
            unrelated_hash_before=hashlib.sha256(rest_before.encode()).hexdigest()[:16],
            unrelated_hash_after=hashlib.sha256(rest_after.encode()).hexdigest()[:16],
        )
        return patch

    @staticmethod
    def apply(system_prompt: str, patch: PromptPatch) -> str:
        return system_prompt.replace(patch.before, patch.after, 1)

    @staticmethod
    def unrelated_unchanged(patch: PromptPatch) -> bool:
        return patch.unrelated_hash_before == patch.unrelated_hash_after

    @staticmethod
    def within_limit(patch: PromptPatch, limit: int = 40) -> bool:
        return patch.edit_distance <= limit
