"""Deterministic synthetic snapshots for demos, tests and screenshots.

The demo never inspects real projects, config, state, network or Telegram.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from byte_bot.model import (
    AdapterInfo,
    Blocker,
    Check,
    CheckResult,
    CheckScope,
    Event,
    Freshness,
    Lifecycle,
    Machine,
    Project,
    RepositoryRef,
    Session,
    SessionRole,
    Snapshot,
    SourceHealth,
    SourceStatus,
    Usage,
)

DEMO_MACHINE = Machine(id="demo-machine", display_name="Demo workstation")
DEMO_PROJECT = Project(
    id="atlas",
    label="Project Atlas",
    roots=("/demo/atlas",),
    worktrees=(
        RepositoryRef(
            root="/demo/atlas",
            worktree_path="/demo/atlas",
            branch="feat/byte-dashboard",
            commit="0123456789abcdef0123456789abcdef01234567",
        ),
    ),
    adapter_instance_ids=("demo-opencode",),
)
DEMO_ADAPTER = AdapterInfo(
    name="synthetic-demo",
    instance_id="demo-opencode",
    version="demo-v1",
    capabilities=("sessions", "checks", "events"),
    provider="synthetic",
)
DEMO_TIME = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class DemoScenario:
    """One named synthetic snapshot plus its deterministic render time."""

    scenario_id: str
    label: str
    snapshot: Snapshot
    viewed_at: datetime


def _session(
    lifecycle: Lifecycle,
    *,
    freshness: Freshness = Freshness.FRESH,
    observed_at: datetime = DEMO_TIME,
) -> Session:
    return Session(
        id="demo-machine/demo-opencode/cedar/work-1",
        adapter_instance_id="demo-opencode",
        native_id="cedar",
        work_id="work-1",
        project_id="atlas",
        role=SessionRole.WORKER,
        title="Worker Cedar",
        model="example-code-model",
        provider="synthetic",
        lifecycle=lifecycle,
        observed_at=observed_at,
        last_activity_at=observed_at,
        freshness=freshness,
    )


def _check(
    result: CheckResult,
    *,
    observed_at: datetime = DEMO_TIME,
) -> Check:
    return Check(
        id="demo-checks",
        name="unit tests",
        observed_at=observed_at,
        scope=CheckScope.PROJECT,
        project_id="atlas",
        result=result,
        commit="demo123",
    )


def _health(
    status: SourceStatus,
    *,
    detail: str | None = None,
) -> SourceHealth:
    return SourceHealth(
        source_id="demo-opencode",
        status=status,
        detail=detail,
        observed_at=DEMO_TIME,
    )


def _event(kind: str) -> Event:
    return Event(
        id=f"demo-{kind}",
        source_id="demo-opencode",
        kind=kind,
        observed_at=DEMO_TIME,
        occurred_at=DEMO_TIME,
        entity_id="demo-machine/demo-opencode/cedar/work-1",
    )


def _snapshot(
    *,
    sessions: tuple[Session, ...] = (),
    blockers: tuple[Blocker, ...] = (),
    checks: tuple[Check, ...] = (),
    events: tuple[Event, ...] = (),
    health: SourceHealth,
) -> Snapshot:
    return Snapshot(
        machine=DEMO_MACHINE,
        generated_at=DEMO_TIME,
        projects=(DEMO_PROJECT,),
        adapters=(DEMO_ADAPTER,),
        sessions=sessions,
        blockers=blockers,
        checks=checks,
        events=events,
        source_health=(health,),
    )


def demo_scenarios() -> tuple[DemoScenario, ...]:
    """Return the complete fixed demo storyboard in presentation order."""

    stale_time = DEMO_TIME - timedelta(minutes=12)
    viewed_at = DEMO_TIME + timedelta(seconds=2)
    blocked = Blocker(
        id="demo-review-blocker",
        reason="review",
        summary="Waiting for local review",
        observed_at=DEMO_TIME,
        session_id="demo-machine/demo-opencode/cedar/work-1",
        project_id="atlas",
    )

    return (
        DemoScenario(
            "healthy",
            "Healthy and quiet",
            _snapshot(health=_health(SourceStatus.OK)),
            viewed_at,
        ),
        DemoScenario(
            "running",
            "Agent working",
            _snapshot(
                sessions=(_session(Lifecycle.RUNNING),),
                checks=(_check(CheckResult.PENDING),),
                events=(_event("worker_started"),),
                health=_health(SourceStatus.OK),
            ),
            viewed_at,
        ),
        DemoScenario(
            "ready",
            "Ready for review",
            _snapshot(
                sessions=(_session(Lifecycle.READY),),
                checks=(_check(CheckResult.PASS),),
                events=(_event("lifecycle_changed"),),
                health=_health(SourceStatus.OK),
            ),
            viewed_at,
        ),
        DemoScenario(
            "blocked",
            "Blocked",
            _snapshot(
                sessions=(_session(Lifecycle.BLOCKED),),
                blockers=(blocked,),
                checks=(_check(CheckResult.FAIL),),
                events=(_event("blocker_opened"),),
                health=_health(SourceStatus.OK),
            ),
            viewed_at,
        ),
        DemoScenario(
            "completed",
            "Completed",
            _snapshot(
                sessions=(_session(Lifecycle.DONE),),
                checks=(_check(CheckResult.PASS),),
                events=(_event("lifecycle_changed"),),
                health=_health(SourceStatus.OK),
            ),
            viewed_at,
        ),
        DemoScenario(
            "stale",
            "Stale evidence",
            _snapshot(
                sessions=(
                    _session(
                        Lifecycle.RUNNING,
                        freshness=Freshness.STALE,
                        observed_at=stale_time,
                    ),
                ),
                health=_health(
                    SourceStatus.DEGRADED,
                    detail="Synthetic source delayed",
                ),
            ),
            viewed_at,
        ),
        DemoScenario(
            "unknown",
            "Unknown state",
            _snapshot(
                sessions=(
                    _session(
                        Lifecycle.UNKNOWN,
                        freshness=Freshness.UNKNOWN,
                    ),
                ),
                health=_health(SourceStatus.UNKNOWN),
            ),
            viewed_at,
        ),
    )


def dashboard_demo_scenario() -> DemoScenario:
    """Return a richer synthetic workspace for the interactive TUI showcase."""

    viewed_at = DEMO_TIME + timedelta(seconds=2)
    cedar_project = Project(
        id="cedar",
        label="Project Cedar",
        roots=("/demo/cedar",),
        worktrees=(
            RepositoryRef(
                root="/demo/cedar",
                worktree_path="/demo/cedar",
                branch="main",
                commit="89abcdef0123456789abcdef0123456789abcdef",
            ),
        ),
        adapter_instance_ids=("demo-codex",),
    )
    codex_adapter = AdapterInfo(
        name="synthetic-demo",
        instance_id="demo-codex",
        version="demo-v1",
        capabilities=("sessions", "checks", "events"),
        provider="synthetic",
    )

    atlas_worker = Session(
        id="demo-machine/demo-opencode/cedar/work-1",
        adapter_instance_id="demo-opencode",
        native_id="cedar",
        work_id="work-1",
        project_id="atlas",
        role=SessionRole.WORKER,
        title="Worker Cedar",
        model="example-code-model",
        provider="synthetic",
        lifecycle=Lifecycle.RUNNING,
        observed_at=DEMO_TIME,
        last_activity_at=DEMO_TIME,
        freshness=Freshness.FRESH,
        usage=Usage(
            scope="session",
            mode="cumulative",
            measured_at=DEMO_TIME,
            total_tokens=18_420,
            context_used_tokens=21_600,
            context_limit_tokens=65_536,
        ),
    )
    atlas_reviewer = Session(
        id="demo-machine/demo-opencode/maple/review-1",
        adapter_instance_id="demo-opencode",
        native_id="maple",
        work_id="review-1",
        project_id="atlas",
        role=SessionRole.COORDINATOR,
        title="Reviewer Maple",
        model="example-review-model",
        provider="synthetic",
        lifecycle=Lifecycle.READY,
        observed_at=DEMO_TIME - timedelta(seconds=7),
        last_activity_at=DEMO_TIME - timedelta(seconds=7),
        freshness=Freshness.RECENT,
        usage=Usage(
            scope="session",
            mode="cumulative",
            measured_at=DEMO_TIME - timedelta(seconds=7),
            total_tokens=5_180,
            context_used_tokens=10_240,
            context_limit_tokens=32_768,
        ),
    )
    cedar_worker = Session(
        id="demo-machine/demo-codex/birch/work-2",
        adapter_instance_id="demo-codex",
        native_id="birch",
        work_id="work-2",
        project_id="cedar",
        role=SessionRole.WORKER,
        title="Worker Birch",
        model="example-codex-model",
        provider="synthetic",
        lifecycle=Lifecycle.DONE,
        observed_at=DEMO_TIME - timedelta(seconds=38),
        last_activity_at=DEMO_TIME - timedelta(seconds=38),
        freshness=Freshness.RECENT,
    )

    checks = (
        Check(
            id="demo-atlas-tests",
            name="unit tests",
            observed_at=DEMO_TIME - timedelta(seconds=4),
            scope=CheckScope.PROJECT,
            project_id="atlas",
            result=CheckResult.PASS,
            commit="demo123",
        ),
        Check(
            id="demo-atlas-lint",
            name="lint",
            observed_at=DEMO_TIME - timedelta(seconds=5),
            scope=CheckScope.PROJECT,
            project_id="atlas",
            result=CheckResult.PASS,
            commit="demo123",
        ),
        Check(
            id="demo-cedar-tests",
            name="unit tests",
            observed_at=DEMO_TIME - timedelta(seconds=35),
            scope=CheckScope.PROJECT,
            project_id="cedar",
            result=CheckResult.PASS,
            commit="demo456",
        ),
    )
    events = (
        Event(
            id="demo-atlas-running",
            source_id="demo-opencode",
            kind="worker_started",
            observed_at=DEMO_TIME,
            occurred_at=DEMO_TIME,
            entity_id=atlas_worker.id,
        ),
        Event(
            id="demo-atlas-tool",
            source_id="demo-opencode",
            kind="session.activity",
            observed_at=DEMO_TIME - timedelta(seconds=1),
            occurred_at=DEMO_TIME - timedelta(seconds=1),
            entity_id=atlas_worker.id,
            payload={"kind": "tool", "label": "reading-files", "state": "RUNNING"},
        ),
        Event(
            id="demo-atlas-ready",
            source_id="demo-opencode",
            kind="review_ready",
            observed_at=DEMO_TIME - timedelta(seconds=7),
            occurred_at=DEMO_TIME - timedelta(seconds=7),
            entity_id=atlas_reviewer.id,
        ),
        Event(
            id="demo-atlas-checks",
            source_id="demo-opencode",
            kind="checks_passed",
            observed_at=DEMO_TIME - timedelta(seconds=12),
            occurred_at=DEMO_TIME - timedelta(seconds=12),
            entity_id="atlas",
        ),
        Event(
            id="demo-cedar-done",
            source_id="demo-codex",
            kind="worker_completed",
            observed_at=DEMO_TIME - timedelta(seconds=38),
            occurred_at=DEMO_TIME - timedelta(seconds=38),
            entity_id=cedar_worker.id,
        ),
    )
    snapshot = Snapshot(
        machine=DEMO_MACHINE,
        generated_at=DEMO_TIME,
        projects=(DEMO_PROJECT, cedar_project),
        adapters=tuple(
            sorted((DEMO_ADAPTER, codex_adapter), key=lambda item: item.instance_id)
        ),
        sessions=tuple(
            sorted((atlas_worker, atlas_reviewer, cedar_worker), key=lambda item: item.id)
        ),
        checks=tuple(sorted(checks, key=lambda item: item.id)),
        events=tuple(sorted(events, key=lambda item: item.id)),
        source_health=tuple(
            sorted(
                (
                    SourceHealth(
                        source_id="demo-opencode",
                        status=SourceStatus.OK,
                        observed_at=DEMO_TIME,
                    ),
                    SourceHealth(
                        source_id="demo-codex",
                        status=SourceStatus.OK,
                        observed_at=DEMO_TIME,
                    ),
                ),
                key=lambda item: item.source_id,
            )
        ),
    )
    return DemoScenario(
        "dashboard",
        "Interactive dashboard showcase",
        snapshot,
        viewed_at,
    )


def demo_scenario_ids() -> tuple[str, ...]:
    return tuple(item.scenario_id for item in demo_scenarios())


def select_demo_scenarios(scenario_id: str | None) -> tuple[DemoScenario, ...]:
    scenarios = demo_scenarios()
    if scenario_id is None:
        return scenarios
    return tuple(item for item in scenarios if item.scenario_id == scenario_id)
