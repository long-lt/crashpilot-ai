import logging
from pathlib import Path

from pydantic import BaseModel, Field

from app.context_collector.base import ContextEvent, ContextSource, EventCluster, SourceRunStatus
from app.context_collector.queue import EventBufferQueue
from app.context_collector.sources import (
    CodeAuditContextSource,
    CrashlyticsContextSource,
    InboxJsonContextSource,
)

logger = logging.getLogger(__name__)


class CollectionResult(BaseModel):
    statuses: list[SourceRunStatus] = Field(default_factory=list)
    total_events: int = 0
    clusters: list[EventCluster] = Field(default_factory=list)
    store_path: str = ""


class ContextCollectorManager:
    """Điều phối thu thập ngữ cảnh tự động từ nhiều nguồn linh hoạt -> Buffer & Event Queue."""

    def __init__(self, queue: EventBufferQueue | None = None):
        self._sources: dict[str, ContextSource] = {}
        self.queue = queue or EventBufferQueue()

    def register(self, source: ContextSource) -> None:
        key = source.name
        if hasattr(source, "input_path"):
            key = f"{source.name} [{source.default_project_key}: {source.input_path}]"
        if key in self._sources:
            raise ValueError(f"Nguồn đã đăng ký: {key}")
        self._sources[key] = source

    def list_sources(self) -> list[str]:
        return list(self._sources.keys())

    def collect_all(
        self, only_sources: list[str] | None = None, *,
        project_key: str | None = None, project_keys: set[str] | None = None,
        failed_crashlytics: dict[str, str] | None = None,
    ) -> CollectionResult:
        scope = {project_key} if project_key else project_keys
        failed_crashlytics = failed_crashlytics or {}
        selected = list(self._sources)
        if only_sources:
            selected = []
            for selector in only_sources:
                matches = [key for key, source in self._sources.items() if selector in (key, source.name)]
                selected.extend(matches or [selector])
            selected = list(dict.fromkeys(selected))
        all_events: list[ContextEvent] = []
        statuses: list[SourceRunStatus] = []

        for name in selected:
            source = self._sources.get(name)
            if not source:
                statuses.append(SourceRunStatus(source=name, status="error", message=f"Nguồn '{name}' chưa được đăng ký."))
                continue

            try:
                ready, reason = source.is_configured()
                if not ready:
                    statuses.append(SourceRunStatus(source=name, status="unconfigured", message=reason))
                    continue
                events = source.collect()
                if scope is not None:
                    events = [event for event in events if event.project_key in scope]
                if isinstance(source, CrashlyticsContextSource) and failed_crashlytics:
                    events = [event for event in events if event.project_key not in failed_crashlytics]
                for event in events:
                    event.collector_key = str(getattr(source, "input_path", name))
                all_events.extend(events)
                statuses.append(
                    SourceRunStatus(
                        source=name,
                        status="ok",
                        events_collected=len(events),
                        message=f"Thu thập thành công {len(events)} sự kiện.",
                    )
                )
            except Exception as exc:
                logger.debug("Context source failed", exc_info=True)
                statuses.append(SourceRunStatus(source=name, status="error", message=str(exc)))

        clusters = self.queue.cluster_events(all_events)
        successful = {str(getattr(self._sources[st.source], "input_path", st.source))
                      for st in statuses if st.status == "ok"}
        unavailable = {str(getattr(self._sources[st.source], "input_path", st.source)): st
                       for st in statuses if st.status == "unconfigured"}
        incomplete = any(st.status != "ok" for st in statuses)
        with self.queue.updating():
            retained = []
            for old in self.queue.load():
                for event in old.events:
                    if scope is not None and event.project_key not in scope:
                        retained.append(event)
                        continue
                    origin = event.collector_key or event.source
                    if origin == "crashlytics" and event.project_key in failed_crashlytics:
                        retained.append(event)
                        continue
                    if not event.collector_key and "input_file" in event.metadata:
                        path = Path(event.metadata["input_file"])
                        origin = next((key for key in (*successful, *unavailable) if Path(key) in (path, path.parent)), origin)
                    if (incomplete or only_sources) and origin not in successful:
                        retained.append(event)
                        if origin in unavailable:
                            unavailable[origin].status = "error"
            saved_path = self.queue.save(self.queue.cluster_events(retained + all_events))
        if failed_crashlytics:
            for status in statuses:
                if status.source == "crashlytics":
                    status.status = "error"
                    status.message = " | ".join(f"{pk}: {error}" for pk, error in failed_crashlytics.items())
        # Retained events stay visible, but stale data is never dispatched for execution.
        return CollectionResult(
            statuses=statuses,
            total_events=len(all_events),
            clusters=clusters,
            store_path=str(saved_path),
        )


def create_default_collector(store_path: Path | str = "data/context_queue/clusters.json") -> ContextCollectorManager:
    """Khởi tạo bộ thu thập mặc định gồm: Crashlytics, Code Audit, và Inbox JSON đa năng."""
    manager = ContextCollectorManager(queue=EventBufferQueue(store_path=store_path))
    from app.config import load_projects, project_sources
    crash_projects = {p["key"] for p in load_projects()
                      if any(s.get("type", "").lower() == "crashlytics" for s in project_sources(p))}
    manager.register(CrashlyticsContextSource(project_keys=crash_projects))
    manager.register(CodeAuditContextSource())
    manager.register(InboxJsonContextSource())
    return manager
