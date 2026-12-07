from .base import *  # noqa: F403

DEBUG = env.bool("DEBUG", default=True)  # noqa: F405
SECRET_KEY = SECRET_KEY or "local-only-insecure-key-change-before-deploy"  # noqa: F405
# Local Swagger iteration allows more attempts; production keeps the base cap.
INCIDENT_SUMMARY_RATE_LIMIT = env.int("INCIDENT_SUMMARY_RATE_LIMIT", default=30)  # noqa: F405
if not 1 <= INCIDENT_SUMMARY_RATE_LIMIT <= 100:
    raise RuntimeError("INCIDENT_SUMMARY_RATE_LIMIT must be between 1 and 100")

# Automatically trust any localhost/127.0.0.1 dev origins across standard dev ports
_LOCAL_DEV_PORTS = list(range(5170, 5200)) + [3000, 4173, 8000]
_LOCAL_ORIGINS = [
    f"{proto}://{host}:{port}"
    for proto in ("http", "https")
    for host in ("localhost", "127.0.0.1")
    for port in _LOCAL_DEV_PORTS
]
for _origin in _LOCAL_ORIGINS:
    if _origin not in CORS_ALLOWED_ORIGINS:  # noqa: F405
        CORS_ALLOWED_ORIGINS.append(_origin)  # noqa: F405
    if _origin not in CSRF_TRUSTED_ORIGINS:  # noqa: F405
        CSRF_TRUSTED_ORIGINS.append(_origin)  # noqa: F405
CORS_ALLOWED_ORIGIN_REGEXES = [r"^https?://(localhost|127\.0\.0\.1):[0-9]+$"]
