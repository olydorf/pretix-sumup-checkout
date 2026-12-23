from django.utils.translation import gettext_lazy as _

__version__ = "0.2.0"


class PretixPluginMeta:
    name = _("SumUp Checkout")
    author = "Olydorf IT"
    description = _(
        "Accept online payments via SumUp Payment Widget and Hosted Checkout "
        "(Cards, Apple Pay, Google Pay, PayPal)."
    )
    visible = True
    version = __version__
    category = "PAYMENT"
    compatibility = "pretix>=2026.9.0"
    settings_links = []
    navigation_links = []


default_app_config = "pretix_sumup_checkout.apps.PluginApp"
