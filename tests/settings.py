from pretix.testutils.settings import *  # noqa: F401, F403

if "pretix_sumup_checkout" not in INSTALLED_APPS:  # noqa: F405
    INSTALLED_APPS = list(INSTALLED_APPS) + ["pretix_sumup_checkout"]  # noqa: F405
