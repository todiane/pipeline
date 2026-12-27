# crm/preferences.py
"""Applies the owner's settings (currency symbol, time zone) everywhere."""
from zoneinfo import ZoneInfo

from django.db import DatabaseError
from django.utils import timezone

from .models import Preferences


def activate_time_zone(preferences=None):
    """Use the owner's time zone for "today" and every displayed date."""
    try:
        preferences = preferences or Preferences.load()
        timezone.activate(ZoneInfo(preferences.time_zone))
    except (DatabaseError, KeyError, ValueError):
        timezone.deactivate()  # back to TIME_ZONE in settings.py


class PreferencesMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.preferences = Preferences.load()
        activate_time_zone(request.preferences)
        try:
            return self.get_response(request)
        finally:
            timezone.deactivate()


def currency(request):
    """Template variable {{ currency }}, e.g. a pound sign."""
    preferences = getattr(request, "preferences", None) or Preferences.load()
    return {"currency": preferences.currency_symbol}
