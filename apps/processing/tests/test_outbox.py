import uuid
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.processing import outbox
from apps.processing.adapters.kafka import BrokerUnavailable
from apps.processing.models import OutboxMessage
from apps.processing.outbox import publish_outbox_batch, record_initial_domain_outbox

from .helpers import create_workflow

pytestmark = pytest.mark.django_db


class RecordingPublisher:
    def __init__(self, *, refuse_keys=()):
        self.messages = []
        self.batches = 0
        self.refuse_keys = set(refuse_keys)

    def publish_batch(self, records, *, timeout):
        self.batches += 1
        self.messages.extend(
            {"topic": record.topic, "key": record.key, "value": record.value} for record in records
        )
        return [record.key not in self.refuse_keys for record in records]


class UnavailablePublisher:
    def publish_batch(self, records, *, timeout):
        raise BrokerUnavailable("Kafka unavailable")


def test_crash_after_broker_publish_republishes_same_outbox_key(monkeypatch):
    event, _workflow, _task = create_workflow()
    record_initial_domain_outbox(event)
    outbox_message = OutboxMessage.objects.get(event=event)
    publisher = RecordingPublisher()
    original_mark = outbox._mark_published

    def crash_before_mark(*_args):
        raise RuntimeError("simulated publisher crash")

    monkeypatch.setattr(outbox, "_mark_published", crash_before_mark)

    with pytest.raises(RuntimeError, match="simulated publisher crash"):
        publish_outbox_batch(publisher, owner=uuid.uuid4())

    outbox_message.refresh_from_db()
    assert outbox_message.published_at is None
    assert len(publisher.messages) == 1
    first_key = publisher.messages[0]["key"]

    OutboxMessage.objects.filter(pk=outbox_message.pk).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1)
    )
    monkeypatch.setattr(outbox, "_mark_published", original_mark)
    result = publish_outbox_batch(publisher, owner=uuid.uuid4())

    outbox_message.refresh_from_db()
    assert result.published == 1
    assert [message["key"] for message in publisher.messages] == [first_key, first_key]
    assert outbox_message.published_at is not None


def test_outbox_broker_failures_back_off_and_stop_at_attempt_limit():
    event, _workflow, _task = create_workflow()
    record_initial_domain_outbox(event)
    row = OutboxMessage.objects.get(event=event)

    with override_settings(OUTBOX_MAX_ATTEMPTS=2):
        first = publish_outbox_batch(UnavailablePublisher(), owner=uuid.uuid4())
        row.refresh_from_db()
        assert first.retried == 1
        assert row.publish_attempts == 1
        assert row.dead_lettered_at is None

        OutboxMessage.objects.filter(pk=row.pk).update(available_at=timezone.now())
        second = publish_outbox_batch(UnavailablePublisher(), owner=uuid.uuid4())

    row.refresh_from_db()
    assert second.dead_lettered == 1
    assert row.publish_attempts == 2
    assert row.dead_lettered_at is not None
    assert row.last_error_code == "KAFKA_UNAVAILABLE"


def test_outbox_batch_publishes_with_one_flush_and_marks_all_rows():
    for _ in range(5):
        event, _workflow, _task = create_workflow()
        record_initial_domain_outbox(event)
    publisher = RecordingPublisher()

    result = publish_outbox_batch(publisher, owner=uuid.uuid4(), batch_size=10)

    assert publisher.batches == 1
    assert len(publisher.messages) == 5
    assert result.published == 5
    assert not OutboxMessage.objects.filter(published_at__isnull=True).exists()
    assert set(OutboxMessage.objects.values_list("publish_attempts", flat=True)) == {1}


def test_outbox_batch_retries_only_the_records_kafka_did_not_confirm():
    events = []
    for _ in range(3):
        event, _workflow, _task = create_workflow()
        record_initial_domain_outbox(event)
        events.append(event)
    refused = str(events[1].id).encode("ascii")

    result = publish_outbox_batch(
        RecordingPublisher(refuse_keys={refused}), owner=uuid.uuid4(), batch_size=10
    )

    assert (result.published, result.retried, result.dead_lettered) == (2, 1, 0)
    refused_row = OutboxMessage.objects.get(event=events[1])
    assert refused_row.published_at is None
    assert refused_row.last_error_code == "KAFKA_UNAVAILABLE"
    assert refused_row.lease_owner is None
    assert OutboxMessage.objects.filter(published_at__isnull=False).count() == 2


class _FakeProducer:
    """Stands in for confluent_kafka.Producer: callbacks fire during flush()."""

    def __init__(self, *, failing_keys=(), refuse_keys=(), undelivered_keys=()):
        self.pending = []
        self.flushes = 0
        self.failing_keys = set(failing_keys)
        self.refuse_keys = set(refuse_keys)
        self.undelivered_keys = set(undelivered_keys)

    def produce(self, *, topic, key, value, callback):
        if key in self.refuse_keys:
            raise BufferError("local queue full")
        self.pending.append((key, callback))

    def flush(self, timeout):
        self.flushes += 1
        for key, callback in self.pending:
            if key not in self.undelivered_keys:
                callback("broker error" if key in self.failing_keys else None, None)
        self.pending = []
        return 0


def test_kafka_adapter_flushes_once_and_reports_each_record():
    from apps.processing.adapters.kafka import ConfluentKafkaPublisher
    from apps.processing.ports import PublishRecord

    adapter = ConfluentKafkaPublisher.__new__(ConfluentKafkaPublisher)
    adapter._producer = _FakeProducer(
        failing_keys={b"b"}, refuse_keys={b"c"}, undelivered_keys={b"d"}
    )
    records = [PublishRecord("t", key, b"{}") for key in (b"a", b"b", b"c", b"d")]

    assert adapter.publish_batch(records, timeout=1.0) == [True, False, False, False]
    assert adapter._producer.flushes == 1
