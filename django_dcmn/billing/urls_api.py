"""Routes under /api/billing/v1/ (package E)."""

from django.urls import path

from .gmail import BillingGmailContactView, BillingGmailContextView

urlpatterns = [
    path('gmail/context/', BillingGmailContextView.as_view(), name='billing_gmail_context'),
    path('gmail/contact/', BillingGmailContactView.as_view(), name='billing_gmail_contact'),
]
