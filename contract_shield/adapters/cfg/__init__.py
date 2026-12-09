"""配置驱动的接入层：目标 / 业务 / 用例 / 规则全部来自外部 YAML。"""

from .loader import load_business, load_target, load_suite, load_rules, ROOT, CONFIG_DIR
from .targets import CFG_ADAPTER_REGISTRY, build_cfg_target, CfgObservation

__all__ = ["load_business", "load_target", "load_suite", "load_rules",
           "ROOT", "CONFIG_DIR", "CFG_ADAPTER_REGISTRY", "build_cfg_target",
           "CfgObservation"]
