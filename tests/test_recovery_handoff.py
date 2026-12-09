"""Execution contract tests. The only dispatcher is an in-memory mock."""

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from governed_agents import (
    ActionContext,
    GovernanceHandler,
    GovernancePipeline,
    GovernanceResult,
    RecoveryAction,
    RecoveryExecutor,
    Verdict,
    VTGovernanceHandler,
)
from governed_agents.aow import AOWHandler, AOWWindow
from governed_agents.approval import ApprovalResponse, ApprovalStatus
from governed_agents.handlers import PIIFilter, UXHandler


class Transform(GovernanceHandler):
    name = "transform"

    def __init__(self, transform):
        self.transform = transform

    async def evaluate(self, context):
        return GovernanceResult.modify(self.transform(context), self.name)


def backend():
    approval = Mock()
    approval.request_approval = AsyncMock()
    approval.check_approval = AsyncMock(
        side_effect=lambda trace: ApprovalResponse(trace, ApprovalStatus.APPROVED, "reviewer")
    )
    approval.cancel_approval = AsyncMock()
    return approval


def simulate_dispatch(outcome):
    dispatch = Mock()
    authorized = outcome.authorized_context
    if authorized is not None:
        dispatch(authorized)
    return dispatch


async def test_scope_retry_delivers_only_the_final_operation():
    pipeline = GovernancePipeline()
    pipeline.add(PIIFilter(redact=False))
    pipeline.add(Transform(lambda ctx: replace(ctx, action="render_summary")))
    pipeline.add(VTGovernanceHandler())
    request = ActionContext(
        action="prepare_summary",
        agent_id="reader",
        vt_tier=1,
        payload={"contact": "fixture@example.com", "items": ["sample"]},
        metadata={"scope": "demo"},
    )

    outcome = await RecoveryExecutor(pipeline).execute(request)

    assert outcome.attempts == 2
    assert outcome.recovery_actions_taken == [RecoveryAction.RETRY_LOWER_SCOPE]
    assert outcome.succeeded
    simulate_dispatch(outcome).assert_called_once_with(
        ActionContext(
            action="render_summary",
            agent_id="reader",
            vt_tier=1,
            payload={"items": ["sample"]},
            metadata={
                "scope": "demo",
                "governance_review_required": True,
                "governance_vt_tier": 1,
                "governance_policy": "log",
            },
        )
    )
    assert "contact" in request.payload


@pytest.mark.parametrize("blocking_priority", [10, 20])
async def test_recovery_starts_at_the_blocking_handler_context(blocking_priority):
    pipeline = GovernancePipeline()
    pipeline.register(Transform(lambda c: replace(c, action="normalized")), priority=10)
    pipeline.register(PIIFilter(redact=False), priority=blocking_priority)
    observer = AsyncMock()
    request = ActionContext(action="incoming", payload={"contact": "fixture@example.com"})

    outcome = await RecoveryExecutor(pipeline, on_recovery=observer).execute(request)

    expected = replace(request, action="normalized", payload={})
    observer.assert_awaited_once_with(RecoveryAction.RETRY_LOWER_SCOPE, expected)
    simulate_dispatch(outcome).assert_called_once_with(expected)


async def test_first_pass_snapshot_isolated_from_request_handler_and_reader():
    seen = []

    def transform(ctx):
        result = replace(ctx, action="render")
        seen.append(result)
        return result

    pipeline = GovernancePipeline()
    pipeline.add(Transform(transform))
    request = ActionContext(action="format", payload={"rows": ["a"]}, metadata={"scope": ["demo"]})
    outcome = await RecoveryExecutor(pipeline).execute(request)
    request.payload["rows"].clear()
    seen[0].metadata["scope"].clear()
    copy = outcome.authorized_context
    copy.action = "local_edit"
    copy.payload.clear()
    simulate_dispatch(outcome).assert_called_once_with(
        ActionContext(action="render", payload={"rows": ["a"]}, metadata={"scope": ["demo"]})
    )


@pytest.mark.parametrize("tier", [2, 3, 4])
async def test_builtin_vt_without_approval_never_authorizes_dispatch(tier):
    pipeline = GovernancePipeline()
    pipeline.add(VTGovernanceHandler())
    request = ActionContext(action="publish", vt_tier=tier)
    outcome = await RecoveryExecutor(pipeline).execute(request)

    assert outcome.final_result.action == Verdict.BLOCK
    assert not outcome.succeeded
    simulate_dispatch(outcome).assert_not_called()


@pytest.mark.parametrize("from_handler", [False, True])
async def test_advisory_marker_remains_non_executable(from_handler):
    pipeline = GovernancePipeline()
    pipeline.add(Transform(lambda ctx: replace(ctx, metadata={"advisory_only": from_handler})))
    request = ActionContext(action="render", metadata={"advisory_only": not from_handler})
    outcome = await RecoveryExecutor(pipeline).execute(request)
    assert outcome.final_result.action == Verdict.BLOCK
    simulate_dispatch(outcome).assert_not_called()


@pytest.mark.parametrize("ux_first", [True, False], ids=["ux-before-vt", "ux-after-vt"])
async def test_vt2_approval_with_ux_delivers_the_approved_operation(ux_first):
    approval = backend()
    pipeline = GovernancePipeline()
    handlers = [UXHandler(), VTGovernanceHandler()]
    for handler in handlers if ux_first else reversed(handlers):
        pipeline.add(handler)
    request = ActionContext("render", "reader", 2, {"rows": [1]}, {"scope": "demo"})

    outcome = await RecoveryExecutor(pipeline, approval_backend=approval).execute(request)

    approval.request_approval.assert_awaited_once()
    sent = approval.request_approval.await_args.args[0]
    approval.check_approval.assert_awaited_once_with(sent.trace_id)
    assert outcome.approved_by == "reviewer"
    assert outcome.attempts == 2
    dispatch = simulate_dispatch(outcome)
    dispatch.assert_called_once()
    authorized = dispatch.call_args.args[0]
    assert (authorized.action, authorized.agent_id, authorized.vt_tier) == ("render", "reader", 2)
    assert authorized.payload == {"rows": [1]}
    assert authorized.metadata["scope"] == "demo"
    assert authorized.metadata["governance_approval_verified"] is True
    assert authorized.metadata["hitl_message"].agent_id == "reader"


async def test_approval_identifies_exact_scope_and_returns_verified_context():
    approval = backend()
    pipeline = GovernancePipeline()
    pipeline.add(VTGovernanceHandler())
    request = ActionContext("render", "reader", 2, {"rows": [1]}, {"scope": "demo"})
    outcome = await RecoveryExecutor(pipeline, approval_backend=approval).execute(request)

    sent = approval.request_approval.await_args.args[0]
    wire = json.dumps(vars(request), sort_keys=True, separators=(",", ":"))
    assert sent.metadata["context_sha256"] == hashlib.sha256(wire.encode("ascii")).hexdigest()
    approval.check_approval.assert_awaited_once_with(sent.trace_id)
    assert outcome.approved_by == "reviewer"
    simulate_dispatch(outcome).assert_called_once_with(
        replace(
            request,
            metadata={
                "scope": "demo",
                "vt2_approved": True,
                "governance_approval_verified": True,
                "governance_vt_tier": 2,
            },
        )
    )


@pytest.mark.parametrize(
    "transform",
    [
        lambda c: replace(c, action="preview"),
        lambda c: replace(c, agent_id="reader2"),
        lambda c: replace(c, vt_tier=1),
        lambda c: replace(c, payload={"rows": [True]}),
        lambda c: replace(c, metadata={**c.metadata, "scope": "other"}),
        lambda c: replace(c, metadata={**c.metadata, "vt2_approved": False}),
    ],
    ids=["action", "principal", "tier", "payload-type", "scope", "approval-flag"],
)
async def test_approval_does_not_transfer_to_a_changed_operation(transform):
    pipeline = GovernancePipeline()
    pipeline.add(VTGovernanceHandler())
    pipeline.add(Transform(transform))
    request = ActionContext("render", "reader", 2, {"rows": [1]}, {"scope": "demo"})
    outcome = await RecoveryExecutor(pipeline, approval_backend=backend()).execute(request)
    assert outcome.final_result.action == Verdict.BLOCK
    simulate_dispatch(outcome).assert_not_called()


async def test_unmatched_approval_receipt_grants_no_execution():
    approval = backend()
    approval.check_approval = AsyncMock(
        return_value=ApprovalResponse("other", ApprovalStatus.APPROVED)
    )
    pipeline = GovernancePipeline()
    pipeline.add(VTGovernanceHandler())
    outcome = await RecoveryExecutor(pipeline, approval_backend=approval).execute(
        ActionContext("render", "reader", 2)
    )
    assert not outcome.succeeded
    simulate_dispatch(outcome).assert_not_called()
    sent = approval.request_approval.await_args.args[0]
    approval.cancel_approval.assert_awaited_once_with(sent.trace_id)


@pytest.mark.parametrize("value", [float("nan"), ("a",), {1: "a"}])
async def test_unrepresentable_approval_subject_stays_blocked(value):
    approval = backend()
    pipeline = GovernancePipeline()
    pipeline.add(VTGovernanceHandler())
    outcome = await RecoveryExecutor(pipeline, approval_backend=approval).execute(
        ActionContext("render", "reader", 2, {"value": value})
    )
    approval.request_approval.assert_not_awaited()
    simulate_dispatch(outcome).assert_not_called()


@pytest.mark.parametrize("change", ["trace", "message", "routing"])
async def test_ux_exemption_is_limited_to_derived_presentation(change):
    def modify(ctx):
        metadata = ctx.metadata.copy()
        if change == "trace":
            metadata["ux_trace_id"] = "unrelated"
        elif change == "message":
            metadata["hitl_message"] = metadata["hitl_message"].model_copy(
                update={"fallback_action": "custom"}
            )
        else:
            metadata["routing"] = "other"
        return replace(ctx, metadata=metadata)

    pipeline = GovernancePipeline()
    pipeline.add(UXHandler())
    pipeline.add(VTGovernanceHandler())
    pipeline.add(Transform(modify))
    approval = backend()
    outcome = await RecoveryExecutor(pipeline, approval_backend=approval).execute(
        ActionContext("render", "reader", 2, {"rows": [1]}, {"routing": "demo"})
    )
    approval.request_approval.assert_awaited_once()
    assert outcome.final_result.action == Verdict.BLOCK
    simulate_dispatch(outcome).assert_not_called()


@pytest.mark.parametrize("change_deadline", [False, True])
async def test_approval_binds_native_opportunity_window(change_deadline):
    now = datetime.now(timezone.utc)
    window = AOWWindow("render", earliest=now - timedelta(days=1), latest=now + timedelta(days=1))
    pipeline = GovernancePipeline()
    pipeline.add(AOWHandler())
    pipeline.add(UXHandler())
    pipeline.add(VTGovernanceHandler())
    if change_deadline:

        def extend(ctx):
            updated = replace(
                ctx.metadata["aow_windows"]["render"], latest=now + timedelta(days=2)
            )
            return replace(ctx, metadata={**ctx.metadata, "aow_windows": {"render": updated}})

        pipeline.add(Transform(extend))
    approval = backend()
    outcome = await RecoveryExecutor(pipeline, approval_backend=approval).execute(
        ActionContext("render", "reader", 2, {"rows": [1]}, {"aow_windows": {"render": window}})
    )
    approval.request_approval.assert_awaited_once()
    assert outcome.succeeded is (not change_deadline)
    assert simulate_dispatch(outcome).call_count == (0 if change_deadline else 1)
