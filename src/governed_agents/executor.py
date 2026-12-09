"""Recovery executor -- stateful governance with automatic recovery.

# Layer: Dynamic (stateful, drives recovery workflows)

Wraps a GovernancePipeline and automatically executes recovery strategies
when actions are blocked. Instead of returning dead suggestions, the
executor ACTS: waits for delays, requests approval, retries with lower
scope, or delegates to human.

This is the difference between a governance library that CHECKS things
and one that DOES things.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace

from governed_agents._approval_scope import approval_digest
from governed_agents.approval import (
    ApprovalBackend,
    ApprovalRequest,
    ApprovalStatus,
)
from governed_agents.handler import ActionContext, GovernanceResult, Verdict
from governed_agents.pipeline import GovernancePipeline
from governed_agents.recovery import RecoveryAction, RecoveryPlan

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ApprovalReceipt:
    subject_sha256: str
    reviewer: str


@dataclass
class RecoveryOutcome:
    """Result of recovery-aware execution."""

    final_result: GovernanceResult
    attempts: int  # How many pipeline evaluations
    recovery_actions_taken: list[RecoveryAction] = field(default_factory=list)
    approved_by: str = ""  # Who approved (if approval was obtained)

    _authorized_context: ActionContext | None = field(default=None, repr=False)

    @property
    def authorized_context(self) -> ActionContext | None:
        """An isolated copy of the final executable context, when authorized."""
        return deepcopy(self._authorized_context) if self.succeeded else None

    @property
    def succeeded(self) -> bool:
        """Did the action ultimately pass governance?"""
        return self.final_result.action == Verdict.ALLOW and self._authorized_context is not None


class RecoveryExecutor:
    """Executes governance with automatic recovery on block.

    Instead of::

        result = await pipeline.execute(ctx)
        if result.action == Verdict.BLOCK:
            print(result.suggestion)  # Dead string

    Use::

        executor = RecoveryExecutor(pipeline)
        outcome = await executor.execute(ctx)
        authorized = outcome.authorized_context
        if authorized is not None:
            await dispatch(authorized)

    Recovery strategies executed automatically:

    - RETRY_AFTER_DELAY: sleeps for the specified duration, then retries
    - RETRY_WITH_APPROVAL: calls ApprovalBackend, waits, retries with approval
    - RETRY_LOWER_SCOPE: removes high-risk payload fields, retries
    - USE_CHEAPER_RESOURCE: sets metadata flag for cheaper model, retries
    - DOWNGRADE_TO_ADVISORY: retains the block and ends automatic recovery
    - DELEGATE_TO_HUMAN, BATCH_WITH_OTHERS, SPLIT_ACTION: not auto-executed
      (these require external coordination; reported in outcome)

    Args:
        pipeline: The governance pipeline to execute.
        approval_backend: Optional backend for VT2+ approval workflows.
        max_retries: Maximum recovery attempts before giving up.
        max_delay_seconds: Maximum delay for RETRY_AFTER_DELAY (safety cap).
        on_recovery: Optional callback invoked when recovery is attempted.
    """

    def __init__(
        self,
        pipeline: GovernancePipeline,
        approval_backend: ApprovalBackend | None = None,
        max_retries: int = 3,
        max_delay_seconds: float = 60.0,
        on_recovery: (Callable[[RecoveryAction, ActionContext], Awaitable[None]] | None) = None,
    ) -> None:
        self._pipeline = pipeline
        self._approval = approval_backend
        self._max_retries = max_retries
        self._max_delay = max_delay_seconds
        self._on_recovery = on_recovery

    async def execute(self, context: ActionContext) -> RecoveryOutcome:
        """Execute the pipeline with automatic recovery on block."""
        actions_taken: list[RecoveryAction] = []
        current_ctx = deepcopy(context)
        receipt: _ApprovalReceipt | None = None
        attempt = 0

        while True:
            attempt += 1
            advisory_only = bool(current_ctx.metadata.get("advisory_only"))
            result, evaluated = await self._pipeline.execute_with_context(current_ctx)
            if advisory_only or evaluated.metadata.get("advisory_only"):
                if result.action != Verdict.BLOCK:
                    result = GovernanceResult.abort("recovery_executor", "Advisory-only action")
                break

            if result.action == Verdict.ALLOW:
                if receipt is not None and (
                    evaluated.metadata.get("vt2_approved") is not True
                    or approval_digest(evaluated) != receipt.subject_sha256
                ):
                    result = GovernanceResult.abort(
                        "recovery_executor", "Final action differs from the approved request"
                    )
                    break
                return RecoveryOutcome(
                    final_result=result,
                    attempts=attempt,
                    recovery_actions_taken=actions_taken,
                    approved_by=receipt.reviewer if receipt else "",
                    _authorized_context=deepcopy(evaluated),
                )

            if (
                result.action != Verdict.BLOCK
                or result.recovery is None
                or attempt > self._max_retries
            ):
                break

            plan = result.recovery
            for action in plan.all_actions:
                if action == RecoveryAction.DOWNGRADE_TO_ADVISORY:
                    # The blocked operation can be described to a human. Performing
                    # a recommendation would require its own action and policy check.
                    actions_taken.append(action)
                    if self._on_recovery:
                        advisory = replace(
                            evaluated, metadata={**evaluated.metadata, "advisory_only": True}
                        )
                        await self._on_recovery(action, deepcopy(advisory))
                    return RecoveryOutcome(result, attempt, actions_taken)

                new_ctx, grant = await self._execute_recovery(action, evaluated, plan)
                if new_ctx is not None:
                    break
            else:
                break

            if grant is not None:
                receipt = grant

            actions_taken.append(action)
            if self._on_recovery:
                await self._on_recovery(action, deepcopy(new_ctx))
            logger.info(
                "RecoveryExecutor: attempt %d, action=%s, recovery=%s",
                attempt,
                evaluated.action,
                action.value,
            )
            current_ctx = new_ctx

        return RecoveryOutcome(result, attempt, actions_taken)

    async def _execute_recovery(
        self,
        action: RecoveryAction,
        ctx: ActionContext,
        plan: RecoveryPlan,
    ) -> tuple[ActionContext | None, _ApprovalReceipt | None]:
        """Execute a recovery action.

        Return the retry context and any receipt issued for this exact request.
        """

        if action == RecoveryAction.RETRY_AFTER_DELAY:
            delay = min(
                plan.context.get("delay_seconds", 5.0),
                self._max_delay,
            )
            await asyncio.sleep(delay)
            return ctx, None  # Same context, just delayed

        if action == RecoveryAction.RETRY_WITH_APPROVAL:
            if self._approval is None:
                return None, None  # No approval backend configured

            ctx = deepcopy(ctx)
            digest = approval_digest(ctx)
            if digest is None:
                return None, None
            trace_id = f"recovery-{uuid.uuid4().hex}"
            request = ApprovalRequest(
                trace_id=trace_id,
                action=ctx.action,
                agent_id=ctx.agent_id,
                vt_tier=ctx.vt_tier,
                metadata={"context_sha256": digest},
                summary=f"Recovery: approve '{ctx.action}' by '{ctx.agent_id}'",
            )
            await self._approval.request_approval(request)

            # Poll for approval (with timeout from plan context)
            timeout = plan.context.get("timeout_seconds", 30)
            loop = asyncio.get_event_loop()
            deadline = loop.time() + timeout

            while loop.time() < deadline:
                response = await self._approval.check_approval(trace_id)
                if response is not None:
                    if response.trace_id != trace_id:
                        await self._approval.cancel_approval(trace_id)
                        return None, None
                    if response.status == ApprovalStatus.APPROVED:
                        new_meta = {**ctx.metadata, "vt2_approved": True}
                        return (
                            replace(ctx, metadata=new_meta),
                            _ApprovalReceipt(digest, response.responded_by),
                        )
                    if response.status == ApprovalStatus.DENIED:
                        return None, None
                    if response.status == ApprovalStatus.DEFERRED:
                        return None, None
                await asyncio.sleep(0.5)

            # Timeout
            await self._approval.cancel_approval(trace_id)
            return None, None

        if action == RecoveryAction.RETRY_LOWER_SCOPE:
            pii_fields = plan.context.get("pii_fields", [])
            high_risk = plan.context.get("high_risk_fields", [])
            drop = set(pii_fields) | set(high_risk)
            lower_payload = {k: v for k, v in ctx.payload.items() if k not in drop}
            return replace(ctx, payload=lower_payload), None

        if action == RecoveryAction.USE_CHEAPER_RESOURCE:
            new_meta = {**ctx.metadata, "use_cheaper_model": True}
            estimated = ctx.metadata.get("estimated_cost_usd", 0)
            if estimated > 0:
                new_meta["estimated_cost_usd"] = estimated * 0.3
            return replace(ctx, metadata=new_meta), None

        # DELEGATE_TO_HUMAN, BATCH_WITH_OTHERS, SPLIT_ACTION
        # These require external coordination and can't be auto-executed
        return None, None
