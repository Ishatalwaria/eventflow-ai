import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]

VALID_PRODUCTION_ENV = {
    "DJANGO_SETTINGS_MODULE": "config.settings.production",
    "DJANGO_SECRET_KEY": "x" * 64,
    "METRICS_TOKEN": "m" * 40,
    "ALLOWED_HOSTS": "api.example.com",
    "DATABASE_URL": "postgresql://app:secret@db.example.com:5432/eventflow",
    "POSTGRES_PASSWORD": "unused-in-production",
    "KAFKA_BOOTSTRAP_SERVERS": "kafka.example.com:9093",
    "KAFKA_SECURITY_PROTOCOL": "SSL",
    "RABBITMQ_HOST": "rabbit.example.com",
    "RABBITMQ_USE_TLS": "true",
    "RABBITMQ_USERNAME": "eventflow",
    "RABBITMQ_PASSWORD": "r" * 32,
    "CLICKHOUSE_HOST": "clickhouse.example.com",
    "CLICKHOUSE_SECURE": "true",
    "CLICKHOUSE_PASSWORD": "clickhouse-secret",
    "INCIDENT_LLM_PROVIDER": "gemini",
    "GEMINI_API_KEY": "test-key",
    "CORS_ALLOWED_ORIGINS": "https://app.example.com",
    "CSRF_TRUSTED_ORIGINS": "https://app.example.com",
}

PRINT_CORS = (
    "from django.conf import settings; "
    "print(settings.CORS_ALLOWED_ORIGINS, settings.CORS_ALLOWED_ORIGIN_REGEXES)"
)


def load_production_settings(**overrides):
    # base.py reads .env with setdefault, so setting every checked variable here keeps
    # a developer's local .env from changing the outcome.
    env = {key: value for key, value in os.environ.items() if key in {"PATH", "SYSTEMROOT", "HOME"}}
    env.update(VALID_PRODUCTION_ENV, **overrides)
    return subprocess.run(
        [sys.executable, "-c", f"import django; django.setup(); {PRINT_CORS}"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_production_trusts_only_configured_https_origins():
    result = load_production_settings()
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['https://app.example.com'] []"


@pytest.mark.parametrize(
    "origins",
    [
        "http://localhost:5173",
        "https://127.0.0.1:8443",
        "https://[::1]:8443",
        "http://app.example.com",
    ],
)
@pytest.mark.parametrize("variable", ["CORS_ALLOWED_ORIGINS", "CSRF_TRUSTED_ORIGINS"])
def test_production_rejects_local_or_plain_http_origins(variable, origins):
    result = load_production_settings(**{variable: origins})
    assert result.returncode != 0
    assert "must be non-local https" in result.stderr
