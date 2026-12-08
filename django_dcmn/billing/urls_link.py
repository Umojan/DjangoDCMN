"""Routes under /billing/i/ (package B2)."""

from django.urls import path

from .link import invoice_redirect

urlpatterns = [
    path('<str:token>/', invoice_redirect, name='billing_link'),
]
