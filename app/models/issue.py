from datetime import UTC, datetime

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(UTC)


class StackFrame(BaseModel):
    index: int = 0
    package_or_binary: str | None = None
    file_path: str | None = None
    line_number: int | None = None
    symbol_name: str | None = None
    is_app_code: bool = False
    raw_text: str = ""


class CrashIssue(BaseModel):
    issue_id: str
    project_key: str
    firebase_project_id: str
    platform: str | None = None
    title: str
    subtitle: str | None = None
    issue_type: str = "fatal"  # fatal, non_fatal, anr
    status: str = "open"       # open, closed, muted
    events_count: int = 0
    users_count: int = 0
    first_seen: str | None = None
    last_seen: str | None = None
    issue_url: str
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class CrashDetail(BaseModel):
    issue_id: str
    event_id: str | None = None
    timestamp: str | None = None
    app_version: str | None = None
    os_version: str | None = None
    device_model: str | None = None
    stack_trace_raw: str = ""
    frames: list[StackFrame] = Field(default_factory=list)
    blame_file: str | None = None
    blame_line: int | None = None
    logs: list[str] = Field(default_factory=list)
    keys: dict[str, str] = Field(default_factory=dict)
