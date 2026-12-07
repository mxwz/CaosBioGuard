"""X2000 插件注册入口。

模组能力由内置 :class:`x2000.adapter.X2000DeviceAdapter` 提供；
插件目录只负责按项目插件协议暴露 manifest 与适配器类。
"""

from x2000.adapter import X2000DeviceAdapter


class Plugin(X2000DeviceAdapter):
    def __init__(self, config=None):
        super().__init__('face', 'xitu3d', config or {})
