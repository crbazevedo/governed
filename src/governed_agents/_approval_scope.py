"""Scope of a human approval obtained during recovery."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime

from governed_agents.aow import AOWState, AOWWindow
from governed_agents.handler import ActionContext
from governed_agents.handlers.ux import has_standard_review_message


def _window_subject(window: AOWWindow) -> dict:
    """Include the native time window, deadlines and terminal state in approval."""
    values = vars(window).copy()
    for key in ("earliest", "optimal", "latest"):
        stamp = values[key]
        if stamp is not None:
            if type(stamp) is not datetime:
                raise ValueError("Unsupported window timestamp")
            values[key] = [stamp.isoformat(), stamp.fold]
    if type(window.state) is not AOWState:
        raise ValueError("Unsupported window state")
    values["state"] = window.state.value
    return values


def approval_digest(context: ActionContext) -> str | None:
    """Identify the exact JSON operation presented to the approval backend."""
    # These three fields record approval itself. All application metadata is in scope.
    metadata = context.metadata.copy()
    metadata.pop("vt2_approved", None)
    if metadata.get("governance_approval_verified") is True:
        del metadata["governance_approval_verified"]
    recorded_tier = metadata.get("governance_vt_tier")
    if type(recorded_tier) is int and recorded_tier == context.vt_tier:
        del metadata["governance_vt_tier"]
    if has_standard_review_message(context):
        del metadata["ux_trace_id"]
        del metadata["hitl_message"]
    subject = {
        "action": context.action,
        "agent_id": context.agent_id,
        "vt_tier": context.vt_tier,
        "payload": context.payload,
        "metadata": metadata,
    }

    def json_value(value: object) -> bool:
        # JSON's encoder would silently coerce tuple/list and non-string keys.
        if type(value) is dict:
            return all(type(k) is str and json_value(v) for k, v in value.items())
        if type(value) is list:
            return all(json_value(v) for v in value)
        return type(value) in (type(None), bool, int, float, str)

    try:
        windows = metadata.get("aow_windows")
        if (
            type(windows) is dict
            and windows
            and all(type(w) is AOWWindow for w in windows.values())
        ):
            # Keep the native type distinct from identically shaped application JSON.
            subject["aow_windows"] = {key: _window_subject(w) for key, w in windows.items()}
            del metadata["aow_windows"]
        if not json_value(subject):
            return None
        wire = json.dumps(subject, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (ValueError, RecursionError):
        return None
    return hashlib.sha256(wire.encode("ascii")).hexdigest()
