"""End-to-end simulator test: create -> approve -> simulate full lifecycle.

Drives the EA simulator against the FastAPI TestClient (no MT5, no network).
"""
from __future__ import annotations

import json
import os
import sys

import pytest

# Make the simulator package importable.
_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM = os.path.join(_HERE, "..", "..", "simulator")
sys.path.insert(0, os.path.abspath(_SIM))

from ea_simulator import EASimulator  # noqa: E402

from app import models  # noqa: E402
from app.database import SessionLocal  # noqa: E402

from .conftest import EA_HEADERS, create_signal, register_user  # noqa: E402

VALID = "XAUUSD BUY SL 2343 TP1 2353 TP2 2358 TP3 2363"


def _command_status(command_id):
    db = SessionLocal()
    try:
        return db.get(models.Command, command_id).status
    finally:
        db.close()


def _ledger_status(signal_id):
    db = SessionLocal()
    try:
        return (
            db.query(models.PerformanceLedger)
            .filter(models.PerformanceLedger.signal_id == signal_id)
            .first()
            .result_status
        )
    finally:
        db.close()


def test_full_simulator_flow(client):
    user = register_user(client, "123")
    sig = create_signal(client, VALID)
    approve = client.post(
        f"/signals/{sig['id']}/approve", json={"telegram_user_id": "123"}
    ).json()
    assert approve["result"] == "APPROVED"

    sim = EASimulator(
        http=client,
        user_id=user["id"],
        api_key="test-ea-key",
        delay=0,
        verbose=False,
    )
    cid = approve["command_id"]
    processed = sim.run_once(expected_command_id=cid)
    assert processed is True
    assert _command_status(cid) == "FULLY_CLOSED"

    # Management events recorded.
    db = SessionLocal()
    try:
        events = (
            db.query(models.TradeManagementEvent)
            .filter(models.TradeManagementEvent.command_id == cid)
            .count()
        )
    finally:
        db.close()
    assert events >= 6

    # Ledger reflects a TP outcome.
    assert _ledger_status(sig["id"]) in {"TP3_HIT", "TP2_HIT", "TP1_HIT"}




@pytest.mark.parametrize("terminal_status", ["FAILED", "EXPIRED"])
def test_simulator_does_not_claim_persisted_completion_after_late_receipt(
    client, capsys, monkeypatch, terminal_status
):
    """Accepted late synthetic closure reports do not advance terminal commands."""
    from app.routes import commands as command_routes

    owner = register_user(client, "990100")
    signal = create_signal(client, VALID)
    approval = client.post(
        f"/signals/{signal['id']}/approve",
        json={"telegram_user_id": "990100"},
    )
    assert approval.status_code == 200, approval.text
    command_id = approval.json()["command_id"]

    notifications = []
    monkeypatch.setattr(
        command_routes, "notify_user_and_admins",
        lambda _chat_id, message: notifications.append(message),
    )
    simulator = EASimulator(
        http=client,
        user_id=owner["id"],
        api_key="test-ea-key",
        delay=0,
        verbose=True,
    )
    original_post_event = simulator.post_event
    evidence = {}

    def intercept_final_closure(received_command_id, **fields):
        if fields.get("event_type") == "FULLY_CLOSED":
            evidence["notifications_before"] = len(notifications)
            with SessionLocal() as session:
                command = session.get(models.Command, received_command_id)
                assert command is not None
                command.status = terminal_status
                session.commit()
                ledger = session.query(models.PerformanceLedger).filter_by(
                    signal_id=signal["id"]
                ).one()
                evidence["ledger_before"] = tuple(
                    getattr(ledger, column.name)
                    for column in models.PerformanceLedger.__table__.columns
                )
        original_post_event(received_command_id, **fields)
        if fields.get("event_type") == "FULLY_CLOSED":
            evidence["late_receipt_accepted"] = True
            evidence["notifications_after"] = len(notifications)

    simulator.post_event = intercept_final_closure
    assert simulator.run_once(expected_command_id=command_id) is True
    assert evidence["late_receipt_accepted"] is True
    assert evidence["notifications_after"] == evidence["notifications_before"]

    output = capsys.readouterr().out
    assert (
        "synthetic reports accepted; persisted terminal state not verified"
        in output
    )
    assert "lifecycle complete (FULLY_CLOSED)" not in output

    with SessionLocal() as session:
        assert session.get(models.Command, command_id).status == terminal_status
        ledger = session.query(models.PerformanceLedger).filter_by(
            signal_id=signal["id"]
        ).one()
        ledger_after = tuple(
            getattr(ledger, column.name)
            for column in models.PerformanceLedger.__table__.columns
        )
        assert ledger_after == evidence["ledger_before"]
        receipt = session.query(models.TradeManagementEvent).filter_by(
            command_id=command_id, event_type="FULLY_CLOSED"
        ).one()
        audit = session.query(models.AuditLog).filter_by(
            event_type="MANAGEMENT_EVENT",
            entity_type="management_event",
            entity_id=receipt.id,
        ).one()
        assert json.loads(audit.payload_json)["state_advanced"] is False


def test_simulator_local_idempotency(client):
    user = register_user(client, "123")
    sig = create_signal(client, VALID)
    client.post(f"/signals/{sig['id']}/approve", json={"telegram_user_id": "123"})

    sim = EASimulator(http=client, user_id=user["id"], api_key="test-ea-key",
                      delay=0, verbose=False)
    assert sim.run_once() is True
    # No more pending commands; second run finds nothing.
    assert sim.run_once() is False


def test_simulator_stop_out_records_loss(client):
    user = register_user(client, "124")
    # Multi-target split commands create several synthetic child tickets.
    # Use TP1-only here: this test proves the supported one-child loss path.
    sig = create_signal(client, "XAUUSD BUY SL 2343 TP1 2353")
    approve = client.post(
        f"/signals/{sig['id']}/approve",
        json={"telegram_user_id": "124"},
    ).json()
    assert approve["result"] == "APPROVED"

    sim = EASimulator(
        http=client,
        user_id=user["id"],
        api_key="test-ea-key",
        delay=0,
        verbose=False,
        scenario="stop_out",
    )
    assert sim.run_once() is True
    cid = approve["command_id"]
    assert _command_status(cid) == "FULLY_CLOSED"

    db = SessionLocal()
    try:
        row = (
            db.query(models.PerformanceLedger)
            .filter(models.PerformanceLedger.signal_id == sig["id"])
            .one()
        )
        # Keep this historical pytest node ID: the exact-commit rehearsal
        # allowlist requires it. A STOPPED_OUT stage does not establish -1R.
        assert row.result_status == "STOPPED_OUT"
        assert row.r_result is None
        assert "unverified" in row.final_notes
    finally:
        db.close()
