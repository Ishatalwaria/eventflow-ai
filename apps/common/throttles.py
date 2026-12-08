from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.throttling import SimpleRateThrottle

from .models import APIClient, AuthRateWindow


class DatabaseWindowThrottle(SimpleRateThrottle):
    """Fixed-window rate limit counted in PostgreSQL.

    The default cache is per-process, so a cache-backed throttle would multiply the
    limit by the worker count. Counting in PostgreSQL keeps one limit for all workers.
    Subclasses set ``scope`` and say whose requests are counted together.
    """

    def get_cache_key(self, request, view):
        raise NotImplementedError

    def allow_request(self, request, view):
        if self.rate is None:
            return True
        ident = self.get_cache_key(request, view)[:64]
        duration = timedelta(seconds=self.duration)
        now = timezone.now()
        with transaction.atomic():
            AuthRateWindow.objects.get_or_create(
                scope=self.scope,
                ident=ident,
                defaults={"window_started_at": now, "request_count": 0},
            )
            window = AuthRateWindow.objects.select_for_update().get(scope=self.scope, ident=ident)
            if now - window.window_started_at >= duration:
                window.window_started_at = now
                window.request_count = 0
            if window.request_count >= self.num_requests:
                self.wait_seconds = max(
                    1, int((window.window_started_at + duration - now).total_seconds())
                )
                return False
            window.request_count += 1
            window.save(update_fields=["window_started_at", "request_count"])
        self.wait_seconds = None
        return True

    def wait(self):
        return self.wait_seconds


class AuthRateThrottle(DatabaseWindowThrottle):
    """Per-IP cap for unauthenticated auth endpoints."""

    scope = "auth"

    def get_cache_key(self, request, view):
        return self.get_ident(request) or "unknown"


class EventIngestRateThrottle(DatabaseWindowThrottle):
    """Per-caller cap on event ingestion requests, so one client cannot flood the outbox.

    API clients are counted by client id and dashboard sessions by user id. DRF checks
    throttles after authentication and permissions, so the caller is always known here.
    """

    scope = "event-ingest"

    def get_cache_key(self, request, view):
        if isinstance(request.user, APIClient):
            return f"client:{request.user.pk}"
        return f"user:{request.user.pk}"
