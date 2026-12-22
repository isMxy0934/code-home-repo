"""受信任内置领域扩展加载器（显式静态注册，绝不动态执行 packs/ 或 work/ 中的脚本）。"""

_LOADED = False


def load_builtin_extensions():
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    from . import coding
    coding.register()
