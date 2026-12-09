"""v0.5.1 验收入口（已由 v0.5.2 严格口径取代，保留为兼容入口）。

v0.5.1 的实现把"原版意外通过""未执行到目标规则""正常用例没真正办成"都算成了通过，
这正是 v0.5.2 要修的验收漏判。为避免两套口径并存造成误读，本入口现在直接委托到
acceptance_cfg.py（配置驱动 + 严格判定），不再保留旧的宽松逻辑。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acceptance_cfg import main as _current_main


def main() -> int:
    print("提示：v0.5.1 的宽松验收口径已由 v0.5.2 取代，本次委托到 acceptance_cfg.py。")
    return _current_main()


if __name__ == "__main__":
    raise SystemExit(main())
