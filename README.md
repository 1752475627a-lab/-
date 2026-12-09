# 契约盾

> **项目仍处于早期开发阶段。** 当前为实验性原型，功能和接口可能变化，不建议用于生产环境。

本仓库从本地交付物重建版本快照，并非原始 Git 开发历史。各版本可通过 Git 标签查看；`archive-` 标签表示归档名称与内部版本号不一致的历史验收快照。v0.4.3 未找到可核实的完整源码，v0.4.7～v0.4.10 的本地副本不完整，暂未纳入。

演示台仅展示离线结果，不会执行测试。Windows EXE 仍为模拟样例，HTTP 主验收走进程内回环。Windows 默认编码环境运行 HTML 验收时，可能需要设置 `PYTHONUTF8=1`。

沿用 v0.5.0 的统一引擎（对象无关核心 + 适配器注册表），本版补上**配置驱动的真实接入**
与**严格验收判定**。

## 一、这版修了什么

v0.5.1 有三类验收漏判，本版逐条改为可验证的硬条件：

| 原漏判 | 现在的处理 |
|---|---|
| 正常用例没实际办成也算过 | 正常用例要求原版与修复版都真正办成，且每条检查项都被真正判定 |
| 原版证据被修复版洗掉 | 证据带 role（baseline / subject），两侧各自独立，后跑的不覆盖先跑的 |
| 违规判定"随便哪条失败就算" | 必须原版在**指定规则**上命中、修复版在**同一规则**上通过 |
| 未执行到目标规则 / 连接失败 | 判 error，本次验收直接失败并写明原因 |
| 原版意外通过 | 判 error（"原版意外通过（未命中指定违规）"） |
| 规则取不到证据 | strict 规则：未判定即未满足，不再静默通过 |

## 二、配置驱动的接入

目标、业务、规则、用例全部在 `configs/` 下：

```
configs/
  targets/       每个目标怎么连（文件路径 / 服务模块 / 元素选择器 / 函数名 / 请求体 / 绑定）
  businesses/    每个业务测什么（规则、正常用例、违规用例）
  rules/         规则定义（kind、target、expected、condition、strict）
  cases/         用例脚本（每一步的 op 与参数、期望违规规则）
  subjects/      被测对象本体（HTML 页面 / Python 模块 / HTTP 服务）
```

换目标只改 `targets/*.yaml`；换业务只改 `businesses/*.yaml` 与 `rules`、`cases`；
`contract_shield/core/` 一行不改（验收里会用指纹证明这一点）。

## 三、四个目标（两个非退款业务）

| 目标 | 业务 | 状态 |
|---|---|---|
| 本地 HTML | 图书借阅 | 实测 |
| Windows 窗口 EXE | 会议室预约 | 样例（沙箱无 Windows） |
| 独立 Python 文件 | 会议室预约 | 实测 |
| HTTP 服务 | 会议室预约 | 实测 |

每个目标一条正常成功、一条指定违规，再换修复版复跑；报告给出操作、预期与观测。

## 四、运行

```bash
python -m pytest                  # 65 项
python acceptance_cfg.py          # 主验收（退出码 0 = PASS）
python acceptance_negative.py     # 验收反例：三种漏判必须被判 FAIL
python acceptance_platform.py     # v0.5.0 平台级六类对象验收
```

`acceptance_v051.py` 保留为兼容入口，已委托到 `acceptance_cfg.py`（旧的宽松口径退役）。

## 五、能力边界

- 已实测：本地 HTML、独立 Python 文件、HTTP 服务（进程内回环，协议与监听版一致）。
- 样例：Windows 窗口 EXE（配置化控件树模型，非真实进程注入）。
- 预留扩展（只有适配器接口，不宣称支持）：mobile、Java/Go、database、performance、security。
