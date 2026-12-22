from __future__ import annotations

import pytest

from harness_mem.core.schemas.context_assembly_plan import (
    Budget,
    ContextAssemblyPlan,
    ContextProjectionReceipt,
    DrilldownPointer,
    LAYER_ORDER,
    Layer,
    LayerId,
    PlanEntry,
    TruncationAccounting,
)


def _empty_layer(layer_id: LayerId) -> Layer:
    return Layer(
        layer=layer_id,
        budget=Budget(max_entries=1),
        truncation=TruncationAccounting(available=0, included=0, dropped=0),
    )


def test_receipt_round_trip_keeps_content_free_drilldown() -> None:
    pointer = DrilldownPointer(
        source_id="observation-1",
        read_surface="read_api.get_observations",
        locator={"source_revision": "sha256:one", "session_id": "session-1"},
    )
    layer = _empty_layer("L4")
    layer.entries = [
        PlanEntry(
            layer="L4",
            source_ids=["observation-1"],
            why_included="evidence",
            drilldown=pointer,
        )
    ]
    receipt = ContextProjectionReceipt(
        source_revision="sha256:one",
        before_tokens=10,
        after_tokens=10,
        kept_source_ids=["observation-1"],
        token_basis="tokenizer_estimate",
        drilldown=[pointer],
    )
    plan = ContextAssemblyPlan(
        project_name="demo",
        layers=[
            _empty_layer("L0"),
            _empty_layer("L1"),
            _empty_layer("L2"),
            _empty_layer("L3"),
            layer,
        ],
        projection_receipt=receipt,
    )

    restored = ContextAssemblyPlan.from_dict(plan.to_dict())

    assert restored.projection_receipt == receipt
    assert restored.projection_receipt.source_revision == "sha256:one"
    assert restored.projection_receipt is not None
    assert restored.projection_receipt.drilldown[0].locator == {
        "source_revision": "sha256:one",
        "session_id": "session-1",
    }


def test_legacy_plan_without_receipt_still_deserializes() -> None:
    payload = ContextAssemblyPlan(
        project_name="demo",
        layers=[_empty_layer(layer_id) for layer_id in LAYER_ORDER],
    ).to_dict()
    payload.pop("projection_receipt")

    restored = ContextAssemblyPlan.from_dict(payload)

    assert restored.projection_receipt is None


def test_compacted_requires_an_actual_summary() -> None:
    with pytest.raises(ValueError, match="requires summary_generated=true"):
        ContextProjectionReceipt(
            before_tokens=10,
            after_tokens=5,
            token_basis="tokenizer_estimate",
            outcome="compacted",
        )
