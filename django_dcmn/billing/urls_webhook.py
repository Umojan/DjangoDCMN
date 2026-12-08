"""Routes under /api/square/webhook/ (package B2)."""

from django.urls import path

from .webhook import square_webhook

urlpatterns = [
    path('', square_webhook, name='billing_square_webhook'),
]
