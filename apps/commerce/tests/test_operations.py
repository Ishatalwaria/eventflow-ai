import uuid

import pytest
from apps.commerce.models import InventoryReservation, ReplenishmentRequest
from apps.processing.saga.engine import process_workflow_task as run_stage
from apps.processing.tests.helpers import create_workflow
from apps.processing.workflow_service import process_workflow_task
from apps.workflows.models import OperatorAuditLog, Workflow, WorkflowAttempt
from rest_framework.test import APIClient

pytestmark = pytest.mark.django_db


def _client_for(owner):
    api = APIClient()
    api.force_authenticate(user=owner)
    return api


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user(
        username="ops@example.com", email="ops@example.com", password="ValidPassword123!"
    )


def test_retry_requires_authentication():
    response = APIClient().post(
        f"/api/v1/workflows/{uuid.uuid4()}/retry",
        HTTP_IDEMPOTENCY_KEY="retry-1",
    )
    assert response.status_code in {401, 403}


def test_retry_failed_payment_workflow_is_audited(owner):
    _event, workflow, task = create_workflow(payment_method_token="fail_card", on_hand=2)
    workflow.event.client.owner = owner
    workflow.event.client.save(update_fields=["owner"])
    current = task
    for _ in range(8):
        decision = process_workflow_task(current)
        if decision.action == "ACK":
            break
        current = decision.task
    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.FAILED
    api = _client_for(owner)
    response = api.post(
        f"/api/v1/workflows/{workflow.id}/retry",
        HTTP_IDEMPOTENCY_KEY="retry-payment-1",
    )
    assert response.status_code == 200
    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.QUEUED
    assert OperatorAuditLog.objects.filter(workflow=workflow, action="retry").count() == 1
    again = api.post(
        f"/api/v1/workflows/{workflow.id}/retry",
        HTTP_IDEMPOTENCY_KEY="retry-payment-1",
    )
    assert again.status_code == 200
    assert OperatorAuditLog.objects.filter(workflow=workflow).count() == 1


def test_cancel_active_workflow_releases_reservation(owner):
    _event, workflow, task = create_workflow(on_hand=3)
    workflow.event.client.owner = owner
    workflow.event.client.save(update_fields=["owner"])
    validated = process_workflow_task(task)
    process_workflow_task(validated.task)
    workflow.refresh_from_db()
    assert InventoryReservation.objects.filter(workflow=workflow, status="RESERVED").exists()
    api = _client_for(owner)
    response = api.post(
        f"/api/v1/workflows/{workflow.id}/cancel",
        HTTP_IDEMPOTENCY_KEY="cancel-1",
    )
    assert response.status_code == 200
    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.COMPENSATING
    compensate = {
        "task_version": 1,
        "task_id": f"{workflow.id}:compensate:release_inventory:1",
        "workflow_id": str(workflow.id),
        "event_id": str(workflow.event_id),
        "event_type": "order.created",
        "event_schema_version": 1,
        "workflow_type": "order_fulfillment",
        "stage": "release_inventory",
        "direction": "compensate",
        "correlation_id": workflow.event.correlation_id,
        "request_id": workflow.event.request_id,
        "attempt_number": 1,
        "payload": workflow.event.payload,
        "remaining_compensations": [],
        "terminal_state": "CANCELLED",
    }
    decision = run_stage(compensate)
    workflow.refresh_from_db()
    assert decision.action == "ACK"
    assert workflow.state == Workflow.State.CANCELLED
    assert InventoryReservation.objects.filter(workflow=workflow, status="RELEASED").count() == 1


def _drive(task):
    """Run a task and every follow-up task until the saga stops enqueueing work."""
    decision = None
    for _ in range(20):
        decision = process_workflow_task(task)
        if decision.action not in {"ENQUEUE_NEXT", "ENQUEUE_COMPENSATE"}:
            return decision
        task = decision.task
    raise AssertionError("saga did not settle")


@pytest.fixture
def published(monkeypatch):
    tasks = []
    monkeypatch.setattr("apps.workflows.operations.publish_operator_task", tasks.append)
    # Test transactions never commit, so run on_commit publishes immediately.
    monkeypatch.setattr("apps.workflows.operations.transaction.on_commit", lambda fn: fn())
    return tasks


def _failed_payment_workflow(owner):
    _event, workflow, task = create_workflow(payment_method_token="fail_card", on_hand=2)
    workflow.event.client.owner = owner
    workflow.event.client.save(update_fields=["owner"])
    _drive(task)
    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.FAILED
    return workflow


def _stock(workflow):
    from apps.commerce.models import InventoryItem

    return InventoryItem.objects.get(product__client=workflow.event.client)


def test_retried_declined_payment_fails_again_instead_of_sticking(owner, published):
    workflow = _failed_payment_workflow(owner)
    response = _client_for(owner).post(
        f"/api/v1/workflows/{workflow.id}/retry", HTTP_IDEMPOTENCY_KEY="retry-stuck-1"
    )
    assert response.status_code == 200
    (task,) = published
    assert task["stage"] == "validate_order"  # compensation undid earlier stages

    _drive(task)
    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.FAILED
    assert not InventoryReservation.objects.filter(workflow=workflow, status="RESERVED").exists()
    assert _stock(workflow).reserved == 0
    releases = WorkflowAttempt.objects.filter(
        workflow=workflow, stage="release_inventory", direction="compensate"
    )
    assert sorted(releases.values_list("attempt_number", flat=True)) == [1, 2]


def test_retry_after_compensation_reserves_and_consumes_stock(owner, published):
    from apps.commerce.models import Order

    workflow = _failed_payment_workflow(owner)
    Order.objects.filter(workflow=workflow).update(payment_method_token="ok_card")
    _client_for(owner).post(
        f"/api/v1/workflows/{workflow.id}/retry", HTTP_IDEMPOTENCY_KEY="retry-fixed-card"
    )
    _drive(published[0])

    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.SUCCEEDED
    stock = _stock(workflow)
    assert (stock.on_hand, stock.reserved) == (1, 0)
    assert InventoryReservation.objects.filter(workflow=workflow, status="CONSUMED").count() == 1


def test_cancel_after_earlier_compensation_finishes(owner, published):
    workflow = _failed_payment_workflow(owner)
    api = _client_for(owner)
    api.post(f"/api/v1/workflows/{workflow.id}/retry", HTTP_IDEMPOTENCY_KEY="retry-then-cancel")
    validated = process_workflow_task(published[0])
    process_workflow_task(validated.task)  # reserve_inventory again
    assert InventoryReservation.objects.filter(workflow=workflow, status="RESERVED").exists()

    response = api.post(f"/api/v1/workflows/{workflow.id}/cancel", HTTP_IDEMPOTENCY_KEY="cancel-2")
    assert response.status_code == 200
    _drive(published[1])

    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.CANCELLED
    assert _stock(workflow).reserved == 0


def test_redelivered_compensation_is_not_run_twice(owner, published):
    workflow = _failed_payment_workflow(owner)
    _client_for(owner).post(
        f"/api/v1/workflows/{workflow.id}/retry", HTTP_IDEMPOTENCY_KEY="retry-redeliver"
    )
    task, compensations = published[0], []
    for _ in range(20):
        decision = process_workflow_task(task)
        if decision.action != "ENQUEUE_NEXT" and decision.action != "ENQUEUE_COMPENSATE":
            break
        if decision.action == "ENQUEUE_COMPENSATE":
            compensations.append(decision.task)
        task = decision.task
    attempts_before = WorkflowAttempt.objects.filter(workflow=workflow).count()

    assert process_workflow_task(compensations[-1]).action == "ACK"
    assert WorkflowAttempt.objects.filter(workflow=workflow).count() == attempts_before
    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.FAILED


def _drive_through_retries(task):
    """Like _drive, but also runs the scheduled retries (no broker delay in tests)."""
    decision = None
    for _ in range(30):
        decision = process_workflow_task(task)
        if decision.action not in {"ENQUEUE_NEXT", "ENQUEUE_COMPENSATE", "RETRY"}:
            return decision
        task = decision.task
    raise AssertionError("saga did not settle")


def _timed_out_payment_workflow(owner):
    _event, workflow, task = create_workflow(payment_method_token="timeout_card", on_hand=2)
    workflow.event.client.owner = owner
    workflow.event.client.save(update_fields=["owner"])
    _drive_through_retries(task)
    workflow.refresh_from_db()
    return workflow


def test_timed_out_payment_releases_stock_and_is_dead_lettered(owner):
    from apps.commerce.models import Order, PaymentIntent

    workflow = _timed_out_payment_workflow(owner)

    assert workflow.state == Workflow.State.DEAD_LETTERED
    assert workflow.last_error_code == "PAYMENT_TIMEOUT"
    stock = _stock(workflow)
    assert (stock.on_hand, stock.reserved) == (2, 0)
    assert InventoryReservation.objects.get(workflow=workflow).status == "RELEASED"
    assert Order.objects.get(workflow=workflow).status == Order.Status.FAILED
    # Each timed-out attempt's payment intent rolls back with the failed stage.
    assert not PaymentIntent.objects.filter(workflow=workflow).exists()


def test_replayed_timed_out_payment_does_not_leak_stock(owner, published):
    workflow = _timed_out_payment_workflow(owner)
    response = _client_for(owner).post(
        f"/api/v1/workflows/{workflow.id}/replay", HTTP_IDEMPOTENCY_KEY="replay-timeout-1"
    )
    assert response.status_code == 200
    (task,) = published
    assert task["stage"] == "validate_order"

    _drive_through_retries(task)
    workflow.refresh_from_db()
    assert workflow.state == Workflow.State.DEAD_LETTERED
    assert _stock(workflow).reserved == 0
    assert not InventoryReservation.objects.filter(workflow=workflow, status="RESERVED").exists()


def test_payment_recovery_completes_a_timed_out_order(owner):
    from apps.commerce.models import Order
    from apps.events.contracts import EventEnvelopeSerializer
    from apps.events.services import accept_events
    from apps.processing.contracts import make_workflow_task

    source = _timed_out_payment_workflow(owner)
    envelope = EventEnvelopeSerializer(
        data={
            "event_type": "payment.recovery.requested",
            "schema_version": 1,
            "source": "ops",
            "idempotency_key": "recover-timeout-1",
            "occurred_at": "2026-12-08T10:00:00Z",
            "correlation_id": "recover-timeout",
            "payload": {
                "source_workflow_id": str(source.id),
                "payment_method_token": "ok_card",
            },
        }
    )
    envelope.is_valid(raise_exception=True)
    (result,) = accept_events(
        client=source.event.client, envelopes=[envelope.validated_data], request_id="recover-req"
    )
    event = result.event
    domain_event = {
        "event_id": str(event.id),
        "request_id": event.request_id,
        "workflow_id": str(result.workflow.id),
        "event_type": event.event_type,
        "schema_version": event.schema_version,
        "correlation_id": event.correlation_id,
        "occurred_at": event.occurred_at.isoformat(),
        "recorded_at": event.occurred_at.isoformat(),
        "payload": event.payload,
    }

    _drive(make_workflow_task(domain_event, result.workflow.id))

    result.workflow.refresh_from_db()
    assert result.workflow.state == Workflow.State.SUCCEEDED
    stock = _stock(source)
    assert (stock.on_hand, stock.reserved) == (1, 0)  # re-reserved, then sold
    assert Order.objects.get(workflow=source).status == Order.Status.COMPLETED


def test_replenishment_workflow_increases_stock():
    from datetime import UTC, datetime

    from apps.commerce.models import InventoryItem, Product
    from apps.common.models import APIClient as MachineClient
    from apps.events.models import Event
    from django.contrib.auth.hashers import make_password

    client = MachineClient.objects.create(name="replenish", secret_hash=make_password("x"))
    product = Product.objects.create(
        client=client, sku="ITEM-KEYBOARD", name="Keyboard", active=True
    )
    InventoryItem.objects.create(product=product, on_hand=1, reserved=0)
    event = Event.objects.create(
        client=client,
        event_type="inventory.replenishment.requested",
        schema_version=1,
        source="ops",
        idempotency_key="replenish-1",
        occurred_at=datetime(2026, 11, 3, tzinfo=UTC),
        correlation_id="replenish-corr",
        request_id="replenish-req",
        payload={"sku": "ITEM-KEYBOARD", "quantity": 4, "approval_token": "approve"},
    )
    workflow = Workflow.objects.create(event=event, workflow_type="inventory_replenishment")
    task = {
        "task_version": 1,
        "task_id": f"{workflow.id}:forward:validate_replenishment:1",
        "workflow_id": str(workflow.id),
        "event_id": str(event.id),
        "event_type": event.event_type,
        "event_schema_version": 1,
        "workflow_type": "inventory_replenishment",
        "stage": "validate_replenishment",
        "direction": "forward",
        "correlation_id": event.correlation_id,
        "request_id": event.request_id,
        "attempt_number": 1,
        "payload": event.payload,
    }
    current = task
    for _ in range(6):
        decision = run_stage(current)
        if decision.action == "ACK":
            break
        current = decision.task
    workflow.refresh_from_db()
    product.inventory.refresh_from_db()
    assert workflow.state == Workflow.State.SUCCEEDED
    assert product.inventory.on_hand == 5
    assert ReplenishmentRequest.objects.get(workflow=workflow).status == "APPLIED"
    assert WorkflowAttempt.objects.filter(workflow=workflow, outcome="SUCCEEDED").count() == 4
