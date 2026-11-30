"""Run submission and retrieval.

Actual simulation execution now happens in the background worker (see
`spur_api/worker/tasks.py`) - this module only ever inserts/reads rows and
enqueues jobs, never builds or runs a `Model` itself, keeping the request
path fast regardless of how long a run takes.
"""

import secrets
from uuid import UUID, uuid4

from arq import ArqRedis
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from spur.analysis import DEFAULT_ON_TIME_THRESHOLD, Visit, analyze
from spur.core.event import SimEvent, SimEventType
from spur.core.exception import InputMismatchError
from spur.validation import validate

from spur_api.db.models import (
    ProjectRow,
    RunEventRow,
    RunResultsRow,
    SimulationRunRow,
)
from spur_api.exceptions import (
    NotFoundError,
    ProjectInvalidError,
    RunAnalysisError,
    RunNotReadyError,
)
from spur_api.schemas.run import MAX_SEED, Run, RunStatus, RunSummary
from spur_api.worker.runner import derive_until


_VISITS = TypeAdapter(list[Visit])

# A run in one of these has all the events it will ever have.
_FINISHED = (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED)


def _to_schema(row: SimulationRunRow) -> Run:
    return Run.model_validate(row, from_attributes=True)


def _event_from_row(row: RunEventRow) -> SimEvent:
    return SimEvent(
        time=row.time,
        event=row.event,
        train_uid=row.train_uid,
        component_uid=row.component_uid,
        component_type=row.component_type,
    )


async def submit_run(
    db: AsyncSession,
    redis: ArqRedis,
    project_id: UUID,
    until: int | None,
    chunk_size: int | None,
    seed: int | None = None,
    name: str | None = None,
    seeds: int = 1,
) -> Run:
    """Queue a run, or a batch of `seeds` runs that differ only in seed.

    Returns the first run. The rest of a batch share its `batch_id`.
    """
    project_row = await db.get(ProjectRow, project_id)
    if project_row is None:
        raise NotFoundError(f"Project {project_id} not found")

    # Saving a project is permissive so drafts can be stored, so check it here
    # rather than queue a run that is certain to fail. This also covers
    # projects saved before validation existed. Warnings don't block a run.
    result = validate(project_row.spec)
    if not result.valid:
        errors = sum(i.severity == "error" for i in result.issues)
        raise ProjectInvalidError(
            f"Project {project_id} has {errors} error(s), so it can't be run", result.issues
        )

    if seed is None:
        # Always record a seed, even when the caller didn't ask for one, so
        # any run can be replayed exactly by resubmitting with it.
        seed = secrets.randbelow(MAX_SEED + 2 - seeds)

    batch_id = uuid4() if seeds > 1 else None
    until_target = until if until is not None else derive_until(project_row.spec)
    run_rows = [
        SimulationRunRow(
            project_id=project_id,
            name=name,
            requested_until=until,
            until_target=until_target,
            chunk_size=chunk_size,
            seed=seed + i,
            batch_id=batch_id,
            spec_snapshot=project_row.spec,
            project_version=project_row.version,
        )
        for i in range(seeds)
    ]
    db.add_all(run_rows)
    await db.commit()

    for run_row in run_rows:
        await db.refresh(run_row)
        job = await redis.enqueue_job("run_simulation", str(run_row.id))
        run_row.arq_job_id = job.job_id if job is not None else None
    await db.commit()
    await db.refresh(run_rows[0])
    return _to_schema(run_rows[0])


async def get_run(db: AsyncSession, run_id: UUID) -> Run:
    row = await db.get(SimulationRunRow, run_id)
    if row is None:
        raise NotFoundError(f"Run {run_id} not found")
    return _to_schema(row)


async def list_runs(
    db: AsyncSession,
    project_id: UUID | None,
    status: RunStatus | None,
    batch_id: UUID | None = None,
) -> list[Run]:
    # Each run's copy of its project is large, and not part of the listing.
    stmt = select(SimulationRunRow).options(defer(SimulationRunRow.spec_snapshot))
    if project_id is not None:
        stmt = stmt.where(SimulationRunRow.project_id == project_id)
    if status is not None:
        stmt = stmt.where(SimulationRunRow.status == status)
    if batch_id is not None:
        stmt = stmt.where(SimulationRunRow.batch_id == batch_id)
    result = await db.execute(stmt)
    return [_to_schema(r) for r in result.scalars().all()]


async def rename_run(db: AsyncSession, run_id: UUID, name: str | None) -> Run:
    row = await db.get(SimulationRunRow, run_id)
    if row is None:
        raise NotFoundError(f"Run {run_id} not found")
    row.name = name
    await db.commit()
    await db.refresh(row)
    return _to_schema(row)


async def delete_run(db: AsyncSession, run_id: UUID) -> None:
    row = await db.get(SimulationRunRow, run_id)
    if row is None:
        raise NotFoundError(f"Run {run_id} not found")
    await db.delete(row)
    await db.commit()


async def request_cancel(db: AsyncSession, run_id: UUID) -> Run:
    """Flag a run for cooperative cancellation.

    The worker checks this flag between chunks (see
    `spur_api/worker/tasks.py::is_cancelled`), so cancellation is not
    instantaneous - a run already past its last chunk boundary before
    the flag is set will still finish normally.
    """
    row = await db.get(SimulationRunRow, run_id)
    if row is None:
        raise NotFoundError(f"Run {run_id} not found")
    row.cancel_requested = True
    await db.commit()
    await db.refresh(row)
    return _to_schema(row)


async def get_run_events(
    db: AsyncSession,
    run_id: UUID,
    since_time: int | None = None,
    train_uid: str | None = None,
    component_uid: str | None = None,
    event_type: SimEventType | None = None,
    limit: int = 1000,
    offset: int = 0,
) -> list[SimEvent]:
    run_row = await db.get(SimulationRunRow, run_id)
    if run_row is None:
        raise NotFoundError(f"Run {run_id} not found")

    stmt = select(RunEventRow).where(RunEventRow.run_id == run_id).order_by(
        RunEventRow.seq
    )
    if since_time is not None:
        stmt = stmt.where(RunEventRow.time >= since_time)
    if train_uid is not None:
        stmt = stmt.where(RunEventRow.train_uid == train_uid)
    if component_uid is not None:
        stmt = stmt.where(RunEventRow.component_uid == component_uid)
    if event_type is not None:
        stmt = stmt.where(RunEventRow.event == event_type.value)
    stmt = stmt.offset(offset).limit(limit)

    result = await db.execute(stmt)
    return [_event_from_row(r) for r in result.scalars().all()]


async def _analyze_run(db: AsyncSession, run_id: UUID, on_time_threshold: int):
    run_row = await db.get(SimulationRunRow, run_id)
    if run_row is None:
        raise NotFoundError(f"Run {run_id} not found")
    if run_row.status == RunStatus.QUEUED:
        raise RunNotReadyError(f"Run {run_id} is still queued and has no results yet")

    # Analyse against the spec the run actually used. Runs from before
    # spec_snapshot existed fall back to the live project.
    spec = run_row.spec_snapshot
    if spec is None:
        spec = (await db.get(ProjectRow, run_row.project_id)).spec

    result = await db.execute(
        select(RunEventRow).where(RunEventRow.run_id == run_id).order_by(RunEventRow.seq)
    )
    events = [_event_from_row(r) for r in result.scalars().all()]
    try:
        return run_row.status, analyze(events, spec, on_time_threshold)
    except InputMismatchError as e:
        raise RunAnalysisError(
            f"Run {run_id}'s events do not match its project: {e}"
        ) from e


def _summary(status: RunStatus, analysis) -> RunSummary:
    return RunSummary(
        status=status,
        run=analysis.run,
        components=analysis.components,
        trains=analysis.trains,
    )


async def store_results(db: AsyncSession, run_id: UUID, analysis) -> None:
    """Keep a run's analysis (at the default threshold), so that it is read
    back rather than worked out again. The caller commits."""
    values = {
        "summary": _summary(RunStatus.COMPLETED, analysis).model_dump(
            mode="json", exclude={"status"}
        ),
        "visits": _VISITS.dump_python(analysis.visits, mode="json"),
    }
    # Two requests can work out the same run at once; they get the same answer.
    await db.execute(
        insert(RunResultsRow)
        .values(run_id=run_id, **values)
        .on_conflict_do_update(index_elements=["run_id"], set_=values)
    )


async def analyze_and_store(db: AsyncSession, run_id: UUID) -> None:
    """Work out and keep the results of a run whose events are all in."""
    _, analysis = await _analyze_run(db, run_id, DEFAULT_ON_TIME_THRESHOLD)
    await store_results(db, run_id, analysis)


async def _analysis(db: AsyncSession, run_id: UUID):
    """A run's status and analysis at the default threshold, the analysis
    kept for next time if the run has finished."""
    status, analysis = await _analyze_run(db, run_id, DEFAULT_ON_TIME_THRESHOLD)
    run_row = await db.get(SimulationRunRow, run_id)
    # A run without a snapshot is analysed against its live project, which can
    # still change.
    if status in _FINISHED and run_row.spec_snapshot is not None:
        await store_results(db, run_id, analysis)
        await db.commit()
    return status, analysis


async def _stored(db: AsyncSession, run_id: UUID, column):
    """A finished run's status and one column of its kept results, if any."""
    result = await db.execute(
        select(SimulationRunRow.status, column)
        .join(RunResultsRow, RunResultsRow.run_id == SimulationRunRow.id)
        .where(SimulationRunRow.id == run_id, SimulationRunRow.status.in_(_FINISHED))
    )
    return result.one_or_none()


async def get_run_summary(
    db: AsyncSession, run_id: UUID, on_time_threshold: int
) -> RunSummary:
    if on_time_threshold != DEFAULT_ON_TIME_THRESHOLD:
        return _summary(*await _analyze_run(db, run_id, on_time_threshold))
    stored = await _stored(db, run_id, RunResultsRow.summary)
    if stored is not None:
        try:
            return RunSummary(status=stored.status, **stored.summary)
        except ValidationError:
            pass  # Kept by a spur with other fields; work it out again.
    return _summary(*await _analysis(db, run_id))


async def get_run_visits(
    db: AsyncSession,
    run_id: UUID,
    train_uid: str | None = None,
    component_uid: str | None = None,
    limit: int = 1000,
    offset: int = 0,
) -> list[Visit]:
    visits = None
    stored = await _stored(db, run_id, RunResultsRow.visits)
    if stored is not None:
        try:
            visits = _VISITS.validate_python(stored.visits)
        except ValidationError:
            pass  # As for the summary.
    if visits is None:
        _, analysis = await _analysis(db, run_id)
        visits = analysis.visits
    if train_uid is not None:
        visits = [v for v in visits if v.train_uid == train_uid]
    if component_uid is not None:
        visits = [v for v in visits if v.component_uid == component_uid]
    return visits[offset : offset + limit]
