import secrets

from django.utils import timezone

from .api_keys import hash_api_secret
from .models import APIClient


def create_api_client(name, *, owner=None, can_view_analytics=False):
    secret = secrets.token_urlsafe(32)
    client = APIClient.objects.create(
        name=name,
        owner=owner,
        secret_hash=hash_api_secret(secret),
        can_view_analytics=can_view_analytics,
    )
    return client, f"{client.pk}.{secret}"


def rotate_api_client(client):
    if not client.is_active:
        raise ValueError("A revoked client cannot be rotated.")
    secret = secrets.token_urlsafe(32)
    client.secret_hash = hash_api_secret(secret)
    client.rotated_at = timezone.now()
    client.save(update_fields=["secret_hash", "rotated_at"])
    return f"{client.pk}.{secret}"


def revoke_api_client(client):
    if client.is_active:
        client.revoked_at = timezone.now()
        client.save(update_fields=["revoked_at"])
