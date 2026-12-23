from django.urls import path
from pretix.multidomain import event_url

from . import views

event_patterns = [
    event_url(
        r"^sumup/pay/(?P<order>[^/]+)/(?P<payment>[0-9]+)/(?P<hash>[A-Za-z0-9]+)/$",
        views.PayView.as_view(),
        name="pay",
        require_live=False,
    ),
    event_url(
        r"^sumup/return/(?P<order>[^/]+)/(?P<payment>[0-9]+)/(?P<hash>[A-Za-z0-9]+)/$",
        views.ReturnView.as_view(),
        name="return",
        require_live=False,
    ),
    event_url(
        r"^sumup/status/(?P<order>[^/]+)/(?P<payment>[0-9]+)/(?P<hash>[A-Za-z0-9]+)/$",
        views.StatusView.as_view(),
        name="status",
        require_live=False,
    ),
    event_url(
        r"^sumup/webhook/(?P<payment>[0-9]+)/$",
        views.webhook,
        name="webhook",
        require_live=False,
    ),
]

urlpatterns = [
    path(
        "control/event/<str:organizer>/<str:event>/sumup/sync/<int:payment>/",
        views.ControlSyncView.as_view(),
        name="control_sync",
    ),
]
