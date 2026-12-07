from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.throttling import SimpleRateThrottle

from .models import AuthRateWindow


class AuthRateThrottle(SimpleRateThrottle):
    """Database-backed per-IP cap for unauthenticated auth endpoints.

    The default cache is per-process, so a cache-backed throttle would multiply the
    limit by the worker count. Counting in PostgreSQL keeps one limit for all workers.
    """

    scope = "auth"

    def get_cache_key(self, request, view):
        return self.get_ident(request) or "unknown"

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
