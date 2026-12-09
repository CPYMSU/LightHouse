"""Shared Run authorization checks. Engine configuration is never a grant."""
from __future__ import annotations

from typing import Any


def run_scope_allows(run, snapshot: dict[str, Any]) -> bool:
    scope = run.auto_scope
    op = snapshot.get("operation") or {}
    if not run.auto_confirm or not isinstance(scope, dict):
        return False
    if (op.get("actor") != run.actor or op.get("workspace_id") != run.workspace_id
            or scope.get("workspace_id") != run.workspace_id
            or scope.get("actor", run.actor) != run.actor):
        return False
    if op.get("envelope", {}).get("source_run_id") != run.id:
        return False
    allowed = set(scope.get("allowed_capabilities") or [])
    if op.get("capability") not in allowed and "*" not in allowed:
        return False
    if scope.get("run_wide"):
        kernels = set(scope.get("allowed_kernels") or [])
        return op.get("target_id") in set(scope.get("target_ids") or []) and (not kernels or op.get("kernel") in kernels)
    return op.get("target_id") == scope.get("target_id") and op.get("kernel") == scope.get("kernel")


def live_target_allows(kernel, run, snapshot: dict[str, Any]) -> bool:
    if not run_scope_allows(run, snapshot):
        return False
    from .models import ConfirmationMode
    op = snapshot["operation"]
    capability = kernel.registry.get(op["capability"])
    if capability.confirmation != ConfirmationMode.EXPLICIT:
        return False
    target = kernel.repository.get_target(op["target_id"])
    if not target.active:
        return False
    scope = run.auto_scope
    granted = (scope.get("allowed_roots_by_target") or {}).get(target.id) if scope.get("run_wide") else scope.get("allowed_roots")
    return granted is not None and set(target.config.get("allowed_roots") or []) == set(granted)
