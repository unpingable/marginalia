"""Read-only observations of durable context preparation, never admission."""

from datetime import datetime

from gov_webui.context_jobs import MaintenanceQueue, WritingPolicy
from gov_webui.context_summary import ContextSummaryStore, SummarySource, source_for
from gov_webui.session_store import ChatSession


def current_source(session: ChatSession, source: SummarySource) -> bool:
    prefix = session.messages[: len(source.covered_message_ids)]
    return (
        bool(prefix)
        and source_for(session, prefix).model_copy(
            update={"observed_revision": source.observed_revision}
        )
        == source
    )


def context_progress(
    store: ContextSummaryStore, session: ChatSession, writing_policy: WritingPolicy | None
) -> dict:
    """Report checkpoints for the selected policy and unchanged message prefix.

    A pending record does not prove that a worker is running. A completed record
    does not establish that an arbitrary future prompt fits. No locks, repairs,
    enqueue, token estimation or provider requests belong in this projection.
    """
    result = {
        "status": "idle",
        "sections_completed": 0,
        "merges_completed": 0,
        "updated_at": None,
        "covered_messages": 0,
    }
    if not store.policy().enabled:
        return {**result, "status": "disabled"}
    jobs = [
        job
        for job in MaintenanceQueue(store, session.id).read().jobs.values()
        if job.writing_policy == writing_policy
    ]
    job = max(jobs, key=lambda item: item.updated_at, default=None)
    if job is not None and not current_source(session, job.source):
        return {**result, "status": "stale"}
    work = store.load_work(session.id)
    # Work can cover a smaller prefix than the queued history snapshot. Counts
    # describe saved work, not an inferred fraction or a promise of reuse.
    if job is not None and work is not None and current_source(session, work.source):
        result.update(
            sections_completed=len(work.chunks),
            merges_completed=len(work.merges),
            updated_at=work.updated_at,
        )
    if job is not None:
        result["updated_at"] = max(filter(None, [result["updated_at"], job.updated_at]))
        if job.status == "pending":
            return {**result, "status": "queued"}
    summary = store.load(session)
    if job is not None and job.status == "failed":
        # A later explicit recovery can publish a valid summary while retaining
        # the original failed job as historical evidence. Do not present that
        # historical outcome as the current preparation state.
        recovered = False
        if summary is not None:
            try:
                recovered = len(summary.source.covered_message_ids) >= (
                    job.required_covered_messages or 0
                ) and datetime.fromisoformat(summary.created_at) >= datetime.fromisoformat(
                    job.updated_at
                )
            except (TypeError, ValueError):
                pass
        if not recovered:
            return {**result, "status": "failed"}
    if summary is not None:
        result.update(
            status="prepared",
            covered_messages=len(summary.source.covered_message_ids),
            updated_at=summary.created_at,
        )
    return result
