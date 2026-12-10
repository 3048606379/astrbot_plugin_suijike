"""测试共用：加载插件模块，并提供不带 Star 运行时的实例构造器。

优先使用真实的 astrbot 包；当前环境没有完整 AstrBot（或缺少依赖）时，
安装一个最小的 astrbot 桩，让纯逻辑测试可以独立运行。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def _install_astrbot_stub() -> None:
    import logging
    import sys
    import types

    for name in [n for n in sys.modules if n == "astrbot" or n.startswith("astrbot.")]:
        del sys.modules[name]

    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    api.logger = logging.getLogger("fuxi-active-tests")

    event = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        pass

    class MessageChain:
        pass

    class EventMessageType:
        ALL = "all"

    class _Filter:
        def event_message_type(self, *args, **kwargs):
            return lambda fn: fn

        def on_llm_request(self, *args, **kwargs):
            return lambda fn: fn

        def command(self, *args, **kwargs):
            return lambda fn: fn

    _Filter.EventMessageType = EventMessageType
    event.AstrMessageEvent = AstrMessageEvent
    event.MessageChain = MessageChain
    event.filter = _Filter()

    provider = types.ModuleType("astrbot.api.provider")

    class ProviderRequest:
        pass

    provider.ProviderRequest = ProviderRequest

    star = types.ModuleType("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context=None):
            self.context = context

    class StarTools:
        @staticmethod
        def get_data_dir(*args, **kwargs):
            return "/tmp"

    star.Context = Context
    star.Star = Star
    star.StarTools = StarTools

    api.event = event
    api.provider = provider
    api.star = star
    astrbot.api = api
    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.provider": provider,
            "astrbot.api.star": star,
        }
    )


def _load_plugin_module():
    try:
        import astrbot.api.event  # noqa: F401
        import astrbot.api.provider  # noqa: F401
        import astrbot.api.star  # noqa: F401
    except Exception:
        _install_astrbot_stub()

    import sys
    import types

    # 以包的形式加载，main.py 里的相对导入（.core.xxx）才能解析。
    package_name = "fuxi_plugin_under_test"
    package = types.ModuleType(package_name)
    package.__path__ = [str(PLUGIN_DIR)]
    sys.modules[package_name] = package

    spec = importlib.util.spec_from_file_location(
        f"{package_name}.main", PLUGIN_DIR / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


plugin_main = _load_plugin_module()


def make_plugin(**config):
    """绕过 Star.__init__ 构造一个只带逻辑所需字段的实例。"""
    plugin = object.__new__(plugin_main.FuxiActiveChat)
    plugin.framework_config = dict(config)
    plugin.state = {"overrides": {}}
    plugin.context = None
    plugin._last_save = 0.0
    plugin._can_persist_config = False
    return plugin
