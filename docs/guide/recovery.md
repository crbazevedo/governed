# Recovery

When governance blocks an action, the system provides structured recovery paths that agents can programmatically attempt -- not just human-readable error strings.

This implements [Principle 5: Graceful Degradation](../PRINCIPLES.md#5-graceful-degradation).

## The Problem: Opaque Failures vs Structured Recovery

Most governance systems return a binary result: allowed or denied. When denied, the agent gets a reason string -- `"Rate limit exceeded"` -- but no guidance on what to do next.

The agent's options are: retry blindly, give up, or ask a human. All three waste time.

`governed-agents` returns structured recovery plans with every BLOCK verdict. The agent (or the framework wrapping it) can inspect the plan and attempt automatic recovery.

## RecoveryAction Enum

Every recovery strategy has a typed name:

| Action | When to Use |
|--------|-------------|
| `RETRY_WITH_APPROVAL` | Action was blocked by VT tier. Get human approval and retry. |
| `RETRY_LOWER_SCOPE` | Action was too broad. Reduce scope and retry. |
| `RETRY_AFTER_DELAY` | Rate limit or temporal constraint. Wait and retry. |
| `DELEGATE_TO_HUMAN` | Agent cannot handle this. Route to a human. |
| `DOWNGRADE_TO_ADVISORY` | Advisory handoff. The original action stays blocked. |
| `BATCH_WITH_OTHERS` | Frequency limit. Combine with other pending actions. |
| `USE_CHEAPER_RESOURCE` | Budget limit. Switch to a cheaper model or tool. |
| `SPLIT_ACTION` | Action is too large. Break into smaller parts. |

```python
from governed_agents.recovery import RecoveryAction

# Check what recovery is available
if result.recovery and result.recovery.has(RecoveryAction.RETRY_AFTER_DELAY):
    delay = result.recovery.context.get("delay_seconds", 60)
    await asyncio.sleep(delay)
    result = await pipeline.execute(ctx)  # Retry
```

## RecoveryPlan: Primary + Alternatives + Context

A `RecoveryPlan` is attached to BLOCK results and provides:

- **primary:** The system's best recommendation for recovery.
- **alternatives:** Ranked alternatives if the primary doesn't work.
- **context:** Action-specific data needed for recovery (e.g., delay seconds, blocked scope name).
- **explanation:** Human-readable description of what happened.

```python
from governed_agents.recovery import RecoveryPlan, RecoveryAction

plan = RecoveryPlan(
    primary=RecoveryAction.RETRY_AFTER_DELAY,
    alternatives=[RecoveryAction.BATCH_WITH_OTHERS],
    context={"delay_seconds": 12},
    explanation="Rate limit exceeded for this agent",
)

print(plan.primary)          # RecoveryAction.RETRY_AFTER_DELAY
print(plan.alternatives)     # [RecoveryAction.BATCH_WITH_OTHERS]
print(plan.all_actions)      # [RETRY_AFTER_DELAY, BATCH_WITH_OTHERS]
print(plan.has(RecoveryAction.RETRY_AFTER_DELAY))  # True
```

## Dispatch after automatic recovery

```python
from governed_agents import RecoveryExecutor

outcome = await RecoveryExecutor(pipeline).execute(request)
authorized = outcome.authorized_context
if authorized is not None:
    await dispatch(authorized)
```

The application adapter must resolve the tool, principal, tier, arguments and
execution options from this single snapshot. Reusing the original request or
merging its arguments back in can undo a scope reduction. Treat each returned
copy as read-only during dispatch. `succeeded` is a status field.

Advisory recovery returns the blocking verdict and records
`DOWNGRADE_TO_ADVISORY` in the recovery history. The callback receives a
notification at the existing tier. A separately executable recommendation
requires its own action and governance evaluation.

## GovernanceError in the Decorator

When using the `@governed` decorator, BLOCK results raise `GovernanceError` with the full recovery information:

```python
from governed_agents.decorator import governed, configure, GovernanceError
from governed_agents import VTGovernanceHandler
from governed_agents.handlers import PIIFilter

configure(handlers=[PIIFilter(), VTGovernanceHandler()])

@governed(vt=2)
async def send_email(to: str, body: str):
    return f"Sent to {to}"

try:
    await send_email(to="client@corp.com", body="Proposal")
except GovernanceError as e:
    print(e.suggestion)    # "Request approval via ApprovalBackend..."
    print(e.alternatives)  # ["Present a recommendation for owner review", "Request pre-approval"]

    if e.recovery:
        print(e.recovery.primary)  # RecoveryAction.RETRY_WITH_APPROVAL
```

The `GovernanceError` exposes:

| Attribute | Type | Description |
|-----------|------|-------------|
| `result` | `GovernanceResult` | Full governance result |
| `suggestion` | `str` | Actionable fix hint |
| `alternatives` | `list[str]` | Concrete alternatives |
| `recovery` | `RecoveryPlan | None` | Typed recovery plan |

## Which Handlers Produce Recovery Plans

Every built-in handler that can BLOCK provides structured recovery:

| Handler | Primary Recovery | Context |
|---------|-----------------|---------|
| `VTGovernanceHandler` (VT2) | `RETRY_WITH_APPROVAL` | -- |
| `VTGovernanceHandler` (VT3) | `DOWNGRADE_TO_ADVISORY` | -- |
| `VTGovernanceHandler` (VT4) | `DELEGATE_TO_HUMAN` | -- |
| `RateLimiter` | `RETRY_AFTER_DELAY` | `delay_seconds` |
| `BudgetGatekeeper` | `USE_CHEAPER_RESOURCE` | `current_cost`, `limit` |
| `PIIFilter` (block mode) | `RETRY_LOWER_SCOPE` | `pii_fields` |
| `BlastRadiusHandler` | Varies by constraint | Varies |
| `AOWHandler` | `RETRY_AFTER_DELAY` or `DELEGATE_TO_HUMAN` | `opens_at`, `blocked_by` |
