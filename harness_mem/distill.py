"""Host Agent operations for reviewing finished conversations in local storage."""

from __future__ import annotations

from pathlib import Path

from harness_mem.agent_runtime import agent_backend
from harness_mem.commands import knowledge_pages
from harness_mem.commands.manual_distill import manual_job_guard
from harness_mem.commands.manual_notes import acknowledge, find_passages, reading_page, save_notes
from harness_mem.commands.note_source import NoteSource, ReviewNeeded
from harness_mem.core.schemas.session_distill import SessionDistillJob
from harness_mem.mcp.distill_handlers import tool_prepare_session_distill
from harness_mem.mcp.session_handlers import tool_inspect_sessions
from harness_mem.storage.local_memory_backend import LocalMemoryBackend, resolve_default_data_dir


def _manual_job(backend: LocalMemoryBackend, job_id: str, batch_id: str) -> SessionDistillJob:
    job = backend.transcript_store.get_distill_job(job_id)
    if job is None or not job.manual_only:
        raise ValueError("select the session with Distill.open before reading its pages")
    reason = manual_job_guard(backend, job, batch_id=batch_id)
    if reason:
        raise ValueError(reason)
    return job


def _page(backend, page):
    token = page["page"] if isinstance(page, dict) else page
    batch, job_id, index = token.rsplit(":", 2)
    job = _manual_job(backend, job_id, batch)
    return NoteSource(backend, job), int(index), batch


class LegacyDistill:
    """All progress lives in the selected data directory, across Agent invocations."""

    def __init__(self, data_dir: str | Path | None = None):
        self.data_dir = Path(data_dir) if data_dir is not None else resolve_default_data_dir()

    def sessions(
        self, *, project_root: str | None = None, clients: list[str] | None = None,
        project_name: str | None = None, archived_only: bool = False, batch_id: str | None = None,
    ) -> dict:
        """Inspect eligible sources and previously frozen batches without opening a writer."""
        return tool_inspect_sessions(
            project_root=project_root, project_name=project_name, clients=clients,
            archived_only=archived_only, batch_id=batch_id, _data_dir=self.data_dir,
        )

    def source(
        self, session: dict, *, project_root: str | None = None,
        offset: int = 0, page_chars: int = 16000,
    ) -> dict:
        """Read a bounded source page from a verified inventory selection."""
        return tool_inspect_sessions(
            action="source", session=session, project_root=project_root,
            offset=offset, page_chars=page_chars, _data_dir=self.data_dir,
        )

    def open(
        self, *, sessions: list[dict] | None = None, batch_id: str | None = None,
        project_root: str | None = None, archived_only: bool = False,
        pause: bool = False, continue_batch: bool = False, retry_failures: bool = False,
    ) -> dict:
        """Return the next complete page and related knowledge, without leasing it."""
        if bool(sessions) == bool(batch_id):
            raise ValueError("provide a session selection or its original batch_id")
        with agent_backend(self.data_dir) as backend:
            packet = tool_prepare_session_distill(
                batch_sessions=sessions, batch_id=batch_id, project_root=project_root,
                archived_only=archived_only, pause=pause, continue_batch=continue_batch,
                retry_failures=retry_failures, evidence_mode="raw", _manual_pages=True,
            )
            if not packet.get("success") or not packet.get("distill_job_id") or packet.get("paused"):
                return packet
            job = _manual_job(backend, packet["distill_job_id"], packet["batch_id"])
            return reading_page(NoteSource(backend, job), packet["batch_id"])

    def advance(self, page: str | dict, *, note: str | None = None) -> dict:
        """Acknowledge one fully read page and return the next page of the same source."""
        with agent_backend(self.data_dir) as backend:
            source, index, batch = _page(backend, page)
            acknowledge(source, index, note=note)
            return reading_page(source, batch)

    def find(self, page: str | dict, query: str, *, where: str = "conversation", offset: int = 0) -> dict:
        """Look up passages, paired tool results, or related current knowledge."""
        with agent_backend(self.data_dir) as backend:
            source, _, _ = _page(backend, page)
            try:
                return find_passages(source, query, where, offset)
            except ReviewNeeded as exc:
                return {"success": False, **exc.issue}

    def save(
        self, page: str | dict, notes: list[dict], *, outcome: str | None = None,
        pending: list[str] | None = None, conflicts: list[str] | None = None,
        session_notes: list[str] | None = None, decisions: list[dict] | None = None,
    ) -> dict:
        """Submit final knowledge and optional session-only remarks. Decisions resume legacy jobs only."""
        with agent_backend(self.data_dir) as backend:
            source, index, _ = _page(backend, page)
            try:
                return save_notes(source, index, notes, outcome=outcome, decisions=decisions,
                                  session_notes=[] if session_notes is None else session_notes,
                                  pending=[] if pending is None else pending,
                                  conflicts=[] if conflicts is None else conflicts)
            except ReviewNeeded as exc:
                return {"success": False, "error": "needs_review", "issues": [exc.issue]}

    def cleanup(self, batch_id: str, *, apply: bool = False) -> dict:
        """Preview verified processed sources; apply only an explicitly requested deletion."""
        with agent_backend(self.data_dir):
            return tool_prepare_session_distill(
                batch_id=batch_id, cleanup_processed=True, apply_cleanup=apply,
            )


class Distill:
    """Read native pages on demand and persist only the Agent's final knowledge."""

    def __init__(self, data_dir: str | Path | None = None):
        self.data_dir = Path(data_dir) if data_dir is not None else resolve_default_data_dir()

    source = LegacyDistill.source

    def sessions(
        self, *, project_root: str | None = None, clients: list[str] | None = None,
        project_name: str | None = None, archived_only: bool = False, batch_id: str | None = None,
    ) -> dict:
        if batch_id and batch_id.startswith(knowledge_pages.PREFIX):
            return knowledge_pages.status(self.data_dir, batch_id)
        result = LegacyDistill.sessions(self, project_root=project_root, clients=clients,
                                        project_name=project_name, archived_only=archived_only, batch_id=batch_id)
        return result if batch_id else knowledge_pages.annotate(self.data_dir, result)

    def open(
        self, *, sessions: list[dict] | None = None, batch_id: str | None = None,
        project_root: str | None = None, archived_only: bool = False,
        pause: bool = False, continue_batch: bool = False, retry_failures: bool = False,
    ) -> dict:
        if batch_id and not batch_id.startswith(knowledge_pages.PREFIX):
            raise ValueError("legacy batch: inspect its status, then select native sessions for new work")
        return knowledge_pages.open_batch(self, sessions, batch_id, project_root, archived_only,
                                          pause, continue_batch)

    def save(self, page: str | dict, notes: list[dict]) -> dict:
        """Commit final notes for this page, including an empty list to skip."""
        return knowledge_pages.action(self, page["page"] if isinstance(page, dict) else page, notes=notes)

    def advance(self, page: str | dict) -> dict:
        """Skip an intermediate page only when it has no lasting knowledge."""
        token = page["page"] if isinstance(page, dict) else page
        self.save(token, [])
        return self.open(batch_id=token.split(":")[0])

    def find(self, page: str | dict, query: str, *, where: str = "conversation", offset: int = 0) -> dict:
        """Look up a passage on this page or search existing knowledge on demand."""
        return knowledge_pages.action(self, page["page"] if isinstance(page, dict) else page,
                                      query=query, where=where, offset=offset)

    def cleanup(self, batch_id: str, *, apply: bool = False) -> dict:
        """Knowledge-only batches do not authorize deletion of native files."""
        if batch_id.startswith(knowledge_pages.PREFIX):
            return {"success": False, "error": "no_source_deletion_for_knowledge_batches"}
        return LegacyDistill(self.data_dir).cleanup(batch_id, apply=apply)
