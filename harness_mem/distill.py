"""Host Agent operations for reviewing finished conversations in local storage."""

from __future__ import annotations

from pathlib import Path

from harness_mem.agent_runtime import agent_backend
from harness_mem.commands import knowledge_pages, knowledge_progress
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
    """Review archived conversations through temporary packets and persist only the Agent's final knowledge."""

    def __init__(self, data_dir: str | Path | None = None, *, auto_cleanup: bool = False, archived_only: bool = True):
        if type(auto_cleanup) is not bool:
            raise TypeError("auto_cleanup must be a boolean")
        self._archived_only = archived_only
        self._auto_cleanup = auto_cleanup
        self.data_dir = Path(data_dir) if data_dir is not None else resolve_default_data_dir()

    source = LegacyDistill.source

    def sessions(
        self, *, project_root: str | None = None, clients: list[str] | None = None,
        project_name: str | None = None, archived_only: bool | None = None, batch_id: str | None = None,
    ) -> dict:
        if batch_id and batch_id.startswith(knowledge_pages.PREFIX):
            return knowledge_progress.status(self.data_dir, batch_id, project_root, project_name)
        if batch_id:
            from harness_mem.commands.knowledge_legacy import Resume
            return Resume(self.data_dir).sessions(project_root=project_root, clients=clients, project_name=project_name,
                                                  archived_only=bool(archived_only), batch_id=batch_id)
        archived_only = self._archived_only if archived_only is None else archived_only
        result = tool_inspect_sessions(
            project_root=project_root, project_name=project_name, clients=clients,
            archived_only=archived_only, _data_dir=self.data_dir,
        )
        return knowledge_progress.annotate(self.data_dir, result)

    def open(
        self, *, sessions: list[dict] | None = None, batch_id: str | None = None,
        project_root: str | None = None, archived_only: bool | None = None,
        pause: bool = False, continue_batch: bool = False, retry_failures: bool = False,
    ) -> dict:
        if batch_id and not batch_id.startswith(knowledge_pages.PREFIX):
            from harness_mem.commands.knowledge_legacy import Resume
            return Resume(self.data_dir).open(sessions=sessions, batch_id=batch_id, project_root=project_root,
                                              archived_only=bool(archived_only), pause=pause, continue_batch=continue_batch,
                                              retry_failures=retry_failures)
        archived_only = self._archived_only if archived_only is None else archived_only
        if self._auto_cleanup and not archived_only:
            raise ValueError("automatic cleanup requires archived sources")
        if self._auto_cleanup and sessions:
            self.cleanup(apply=True)
        result = knowledge_pages.open_batch(self, sessions, batch_id, project_root, archived_only,
                                            pause, continue_batch, retry_failures)
        if self._auto_cleanup and result.get("status") == "completed" and result.get("readback_verified"):
            result["cleanup"] = self.cleanup(result["batch_id"], apply=True)
        return result

    def _act(self, method, page, **args):
        token = page["page"] if isinstance(page, dict) else page
        if token.count(":") == 3 and not token.startswith(knowledge_pages.PREFIX):
            raise ValueError("此页不属于当前批次")
        if not token.startswith(knowledge_pages.PREFIX):
            if method == "read":
                raise ValueError("连续回读仅支持 Packet 批次。")
            from harness_mem.commands.knowledge_legacy import Resume
            return getattr(Resume(self.data_dir), method)(page, **args)
        try:
            return knowledge_pages.action(self, token, advance=method == "advance", **args)
        except ReviewNeeded as exc:
            return {"success": False, "error": "needs_review", "issues": [exc.issue]}

    def save(
        self, page: str | dict, notes: list[dict], *, outcome: str | None = None,
        pending: list[str] | None = None, conflicts: list[str] | None = None,
        session_notes: list[str] | None = None, decisions: list[dict] | None = None,
        allowed_owners: list[str] | None = None,
    ) -> dict:
        """Submit the entire session once. Temporary quotes are checked in memory."""
        scope = {}
        if allowed_owners is not None:
            if not isinstance(allowed_owners, list) or not all(isinstance(o, str) for o in allowed_owners):
                raise ValueError("allowed_owners 需要项目名称列表。")
            scope["allowed_owners"] = sorted(set(allowed_owners))
        return self._act("save", page, notes=notes, outcome=outcome, decisions=decisions, **scope,
                         pending=[] if pending is None else pending, conflicts=[] if conflicts is None else conflicts,
                         session_notes=[] if session_notes is None else session_notes)

    def advance(self, page: str | dict, *, note: str | None = None) -> dict:
        """Checkpoint an intermediate page without writing knowledge."""
        return self._act("advance", page, note=note)

    def read(self, page: str | dict, start: int, end: int) -> dict:
        """Read a bounded range of original messages within the selected archive revision."""
        return self._act("read", page, interval=(start, end))

    def find(self, page: str | dict, query: str, *, where: str = "conversation", offset: int = 0) -> dict:
        """Find text, a numbered message, a tool interaction or existing knowledge."""
        return self._act("find", page, query=query, where=where, offset=offset)

    def cleanup(self, batch_id: str | None = None, *, apply: bool = False) -> dict:
        """Preview or apply completed archive cleanup. Omit the ID to recover existing intents."""
        if type(apply) is not bool:
            raise TypeError("apply must be a boolean")
        if batch_id is None or batch_id.startswith(knowledge_pages.PREFIX):
            from harness_mem.commands.archive_cleanup import cleanup
            return cleanup(self.data_dir, batch_id, apply=apply)
        return LegacyDistill(self.data_dir).cleanup(batch_id, apply=apply)
