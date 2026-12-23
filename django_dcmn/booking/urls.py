"""Routes under /booking/panel/."""

from django.urls import path

from .panel.views import client_bookings, free_times, panel, state

urlpatterns = [
    path('', panel, name='booking_panel'),
    path('times/', free_times, name='booking_times'),
    path('client/', client_bookings, name='booking_client'),
    path('state/', state, name='booking_state'),
]
