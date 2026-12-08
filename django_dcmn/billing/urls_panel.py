"""Routes under /billing/panel/ (package C)."""

from django.urls import path

from .panel.demo import demo
from .panel.unlinked import unlinked
from .panel.views import panel, panel_state

urlpatterns = [
    path('', panel, name='billing_panel'),
    path('state/', panel_state, name='billing_panel_state'),
    path('unlinked/', unlinked, name='billing_panel_unlinked'),
    path('demo/', demo, name='billing_panel_demo'),
]
