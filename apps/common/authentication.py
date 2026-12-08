import uuid

from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from .api_keys import hash_api_secret, verify_api_secret
from .models import APIClient

_DUMMY_SECRET_HASH = hash_api_secret("invalid-api-client-secret")


class APIClientAuthentication(BaseAuthentication):
    """Authenticate ``Bearer <client-uuid>.<secret>`` credentials."""

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts:
            return None
        if len(parts) != 2 or parts[0].lower() != b"bearer":
            raise AuthenticationFailed("Use a Bearer client token.")

        try:
            client_id, secret = parts[1].decode("ascii").split(".", maxsplit=1)
            client_uuid = uuid.UUID(client_id)
        except (UnicodeDecodeError, ValueError):
            raise AuthenticationFailed("Invalid client credentials.") from None

        client = APIClient.objects.filter(pk=client_uuid, revoked_at__isnull=True).first()
        if client is None:
            # Do the same hashing work for unknown ids as for known ones.
            verify_api_secret(secret, _DUMMY_SECRET_HASH)
            raise AuthenticationFailed("Invalid client credentials.")
        matches, needs_upgrade = verify_api_secret(secret, client.secret_hash)
        if not matches:
            raise AuthenticationFailed("Invalid client credentials.")
        if needs_upgrade:
            # Replace a legacy PBKDF2 hash once, so later requests take the fast path.
            # The filter on the old hash keeps a concurrent rotation from being undone.
            new_hash = hash_api_secret(secret)
            APIClient.objects.filter(pk=client.pk, secret_hash=client.secret_hash).update(
                secret_hash=new_hash
            )
            client.secret_hash = new_hash

        return client, None

    def authenticate_header(self, request):
        return "Bearer"
