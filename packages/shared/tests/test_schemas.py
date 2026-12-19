import pytest
from pydantic import ValidationError

from rovo_shared.schemas import Citation, TriageDiagnosis, TriageRequest


def test_valid_triage_diagnosis_passes() -> None:
    diag = TriageDiagnosis(
        break_class="SSI mismatch",
        root_cause_summary="Inbound MT300 :57A: quoted expired v1 correspondent BIC.",
        resolution_steps=["Request MT300 AMND from counterparty confirmations desk."],
        escalation_owner="FX Static Data Lead",
        sla_deadline="90 minutes before cutoff",
        confidence_score=0.91,
        citations=[
            Citation(
                source_id="RB-001#sec-3",
                source_type="runbook",
                excerpt="Instruct counterparty to send MT300 AMND with active v2 BIC.",
            )
        ],
    )
    assert diag.break_class == "SSI mismatch"
    assert diag.requires_manual_escalation is False


def test_rejects_invented_break_class() -> None:
    with pytest.raises(ValidationError):
        TriageDiagnosis(
            break_class="network timeout",  # Not in the 5-class Literal
            root_cause_summary="Gateway timed out waiting for confirmation.",
            resolution_steps=["Retry message delivery."],
            escalation_owner="Ops Lead",
            sla_deadline="1 hour",
            confidence_score=0.80,
        )


def test_rejects_extra_hallucinated_field() -> None:
    with pytest.raises(ValidationError):
        TriageRequest(
            query="Why did TRD-2026-0076 fail?",
            invented_key="should_fail",
        )


def test_rejects_out_of_range_confidence_and_empty_steps() -> None:
    with pytest.raises(ValidationError):
        TriageDiagnosis(
            break_class="cutoff miss",
            root_cause_summary="Released payment after currency settlement cutoff.",
            resolution_steps=[],  # Violates min_length=1
            escalation_owner="Treasury Lead",
            sla_deadline="30 minutes",
            confidence_score=95.0,  # Violates le=1.0
        )