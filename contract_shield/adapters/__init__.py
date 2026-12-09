"""被测对象适配器插件。新增对象类型 = 在这里注册一个新适配器，核心引擎不改。

register_all() 只注册首批六类（api / cli / code / web / desktop / mobile）。
对话式 chat 适配器在 builtin 里，但**不在首版注册表里**：它只是演示"同一规则可以
映射到话术证据"，没有作为已支持能力对外宣称。
"""

from .builtin import (DEMO_CODE, SUPPORTED_KINDS, ApiSubjectAdapter, ChatSubjectAdapter,
                      CliSubjectAdapter, CodeSubjectAdapter, GuiSubjectAdapter,
                      WebSubjectAdapter, register_all)

__all__ = ["register_all", "SUPPORTED_KINDS", "DEMO_CODE", "ApiSubjectAdapter",
           "ChatSubjectAdapter", "CliSubjectAdapter", "CodeSubjectAdapter",
           "WebSubjectAdapter", "GuiSubjectAdapter"]
