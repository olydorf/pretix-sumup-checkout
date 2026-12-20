from pretix.base.plugins import PluginConfig

from . import PretixPluginMeta


class PluginApp(PluginConfig):
    name = "pretix_sumup_checkout"
    verbose_name = "SumUp Checkout"
    PretixPluginMeta = PretixPluginMeta

    def ready(self):
        from . import signals  # noqa: F401
