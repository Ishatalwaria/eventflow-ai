import uuid

from django.conf import settings
from django.db import models


class APIClient(models.Model):
    """A client identity with a hash-only bearer secret."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="api_clients",
    )
    name = models.CharField(max_length=120)
    secret_hash = models.CharField(max_length=256)
    can_view_analytics = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    rotated_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True, db_index=True)

    @property
    def is_authenticated(self):
        return True

    @property
    def is_active(self):
        return self.revoked_at is None

    def __str__(self):
        return f"{self.name} ({self.pk})"


class AuthRateWindow(models.Model):
    """Fixed-window request counter shared by every API process."""

    scope = models.CharField(max_length=40)
    ident = models.CharField(max_length=64)
    window_started_at = models.DateTimeField()
    request_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["scope", "ident"], name="auth_rate_window_unique")
        ]
