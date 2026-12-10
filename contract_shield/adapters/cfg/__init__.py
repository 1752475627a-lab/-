"""配置驱动的接入层：目标 / 业务 / 用例 / 规则全部来自外部 YAML。"""

from .loader import load_business, load_target, load_suite, load_rules, load_facts, ROOT, CONFIG_DIR
from .targets import CFG_ADAPTER_REGISTRY, build_cfg_target, CfgObservation
from .url_http import UrlHttpAdapter

__all__ = ["load_business", "load_target", "load_suite", "load_rules", "load_facts",
           "ROOT", "CONFIG_DIR", "CFG_ADAPTER_REGISTRY", "build_cfg_target",
           "CfgObservation", "UrlHttpAdapter", "adapter_for"]


def adapter_for(cfg: dict):
    """按目标配置选适配器：kind=url_http 走独立地址适配器，其余走统一配置适配器。"""
    if cfg.get("kind") == "url_http":
        return UrlHttpAdapter(cfg)
    return build_cfg_target(cfg)
