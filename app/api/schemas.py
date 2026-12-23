"""Pydantic request schemas for CrashPilot AI API endpoints."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, StrictBool


class _FlexModel(BaseModel):
    model_config = ConfigDict(extra="allow")


def as_dict(payload: BaseModel | dict[str, Any] | None) -> dict[str, Any]:
    if payload is None:
        return {}
    if isinstance(payload, BaseModel):
        return payload.model_dump(exclude_unset=True)
    return dict(payload)


class AgentSettingsUpdate(_FlexModel):
    enable_agent_execution: StrictBool | None = None
    default_agent: str | None = None
    routing: dict[str, str] | None = None
    models: dict[str, str] | None = None
    profiles: dict[str, dict[str, Any]] | None = None
    pipeline_steps: dict[str, list[dict[str, Any]]] | None = None


class AgentScanRequest(_FlexModel):
    agent_id: str | None = None
    models: dict[str, str] | None = None


class ProjectUpsertRequest(_FlexModel):
    key: str | None = None
    name: str | None = None
    firebase_project_id: str | None = None
    crashlytics_backend: str | None = None
    platform: str | None = None
    enabled: StrictBool | None = None
    repository_path: str | None = None
    base_branch: str | None = None
    scan_interval_minutes: int | None = None


class WakeupScheduleRequest(_FlexModel):
    enabled: StrictBool | None = None
    schedule_mode: str | None = None
    daily_time: str | None = None
    cron_expr: str | None = None
    action: str | None = None
    enable_launchd: bool | None = None


class HardeningRuleAddRequest(_FlexModel):
    kind: str = "audit_rule"
    id: str | None = None
    pattern: str | None = None
    command: Any = None
    message: str | None = None
    description: str | None = None
    project_key: str | None = None


class HardeningRuleDeleteRequest(_FlexModel):
    kind: str | None = None
    target: Any = None
    id: str | None = None
    pattern: str | None = None
    index: int | None = None
    project_key: str | None = None


class HardeningSamplingAIRequest(_FlexModel):
    limit: int | None = 15
    project_key: str | None = None


class HardeningProposalDecisionRequest(_FlexModel):
    decision: str = "approve"
    scope: str = "global"


class TaskUpdateRequest(_FlexModel):
    priority: str | None = None
    workflow_status: str | None = None
    status: str | None = None


class TaskRetryStepRequest(_FlexModel):
    from_step: int | None = None
    run_id: str | None = None


class FilteredTasksRunRequest(_FlexModel):
    cluster_ids: list[str] | None = None


class PickPathRequest(_FlexModel):
    mode: str = "folder"
