"""Cursor adapter — ingest Cursor agent transcripts into harness-mem."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from harness_mem.adapters.parser import (
    list_session_files,
    parse_cursor_jsonl_session,
    session_sort_key,
)
from harness_mem.adapters.claude_code.project_profile_detector import (
    normalize_project_root,
)
from harness_mem.adapters.protocol import Issue, SessionRecord
from harness_mem.adapters.scan_scheduler import sync_sessions_fairly
from harness_mem.adapters.snapshot import TranscriptSyncResult, persist_session_snapshot
from harness_mem.adapters.source_metadata import metadata_record, read_jsonl_metadata
from harness_mem.adapters.cursor.sqlite_history import (
    CursorHistoryError, CursorSQLiteSource, enumerate_source_records, read_pinned_source,
    discover_sqlite_databases, enumerate_session_metadata, workspace_memberships,
    workspace_owner, metadata_dependency_paths,
    cursor_export_messages,
)
from harness_mem.core.interfaces.memory_backend import MemoryBackend
from harness_mem.core.schemas.observation import Observation
from harness_mem.transcript_chunking import source_uri_from_path

DEFAULT_PROJECTS_DIR = Path.home() / ".cursor" / "projects"


class CursorAdapter:
    """Adapter for ingesting Cursor JSONL agent transcripts."""

    def __init__(
        self,
        backend: MemoryBackend | None,
        projects_dir: Path | None = None,
        *,
        project_root: Path | None = None,
        sqlite_databases: tuple[Path, ...] | None = None,
    ) -> None:
        self.backend = backend
        self.sqlite_databases = sqlite_databases
        self._discover_native = projects_dir is None and sqlite_databases is None
        self._sqlite_sources: dict[tuple[Path, str], CursorSQLiteSource] = {}
        self._sqlite_metadata: dict[tuple[Path, str], SessionRecord] = {}
        self._metadata_databases: tuple[Path, ...] = ()
        self._jsonl_metadata: dict[tuple[Path, str], list[str]] = {}
        # A DB-only fixture override must not read the real JSONL home either.
        self._read_jsonl = projects_dir is not None or sqlite_databases is None
        self.projects_dir = projects_dir or DEFAULT_PROJECTS_DIR
        self.project_root_text = str(project_root) if project_root is not None else None
        self.project_root = (
            _normalize_cursor_project_root(project_root)
            if project_root is not None
            else None
        )

    @staticmethod
    def _jsonl_roots(path: Path) -> list[str]:
        roots, _ = read_jsonl_metadata(path, client="cursor")
        return [root for root in roots if Path(root).is_absolute()]

    def list_session_metadata(
        self, *, archived_only: bool = False, min_size_kb: int = 0, limit: int | None = None,
        issues: list[Issue] | None = None,
    ) -> list[SessionRecord]:
        """List native identities/owners without matching or rendering bodies."""
        self._sqlite_sources = {}
        self._sqlite_metadata = {}
        self._jsonl_metadata = {}
        sessions: list[SessionRecord] = []
        if self._read_jsonl and not archived_only:
            if not self.projects_dir.exists():
                self._append_issue(
                    issues, level="warning", code="projects_dir_missing",
                    message=f"Cursor projects directory does not exist: {self.projects_dir}",
                    path=self.projects_dir,
                )
            else:
                # Directory slugs are locations only; do not use the legacy
                # body/path matcher to establish automatic project ownership.
                for path in self.projects_dir.glob("*/agent-transcripts/*/*.jsonl"):
                    try:
                        if not path.is_file() or path.stat().st_size < min_size_kb * 1024:
                            continue
                        sessions.append(metadata_record(
                            path, path.stem, project_roots=self._jsonl_roots(path),
                            source_kind="jsonl", cursor_project_dir=str(path.parents[2]),
                        ))
                    except (OSError, UnicodeError, ValueError) as exc:
                        self._append_issue(
                            issues, level="warning", code="cursor_metadata_unreadable",
                            message=str(exc), path=path,
                        )
        databases = discover_sqlite_databases() if self._discover_native else (self.sqlite_databases or ())
        self._metadata_databases = tuple(dict.fromkeys(path.absolute() for path in databases))
        memberships = workspace_memberships(self._metadata_databases)
        for database in self._metadata_databases:
            dependencies = metadata_dependency_paths(database, self._metadata_databases)
            for record in enumerate_session_metadata(
                database, issues=issues,
                memberships=(memberships.get(database.parent.parent, {})
                             if database.parent.name == "globalStorage" else None),
            ):
                record["metadata_paths"] = dependencies
                if record["size_bytes"] >= min_size_kb * 1024:
                    sessions.append(record)
        ordered = sorted(sessions, key=self._session_sort_key, reverse=True)
        if limit is not None:
            ordered = ordered[:limit]
        for record in ordered:
            identity = (record["path"].absolute(), record["session_id"])
            if record["source_kind"] == "cursor_sqlite":
                self._sqlite_metadata[identity] = {**record, "project_roots": list(record["project_roots"])}
            else:
                self._jsonl_metadata[identity] = list(record["project_roots"])
        return ordered

    def _current_sqlite_owner(self, database: Path, session_id: str) -> Path | None:
        if database.parent.name == "globalStorage":
            return workspace_memberships(self._metadata_databases).get(
                database.parent.parent, {},
            ).get(session_id)
        return workspace_owner(database.parent / "workspace.json")

    def _selected_sqlite_source(self, path: Path, session_id: str) -> CursorSQLiteSource | None:
        identity = (path.absolute(), session_id)
        metadata = self._sqlite_metadata.get(identity)
        if metadata is None:
            return self._sqlite_sources.get(identity)
        roots = metadata["project_roots"]
        owner = Path(roots[0]) if len(roots) == 1 else None
        if self._current_sqlite_owner(identity[0], session_id) != owner:
            raise CursorHistoryError("cursor_sqlite_ownership_changed")
        if self.project_root is not None and owner != self.project_root.resolve():
            raise CursorHistoryError("cursor_sqlite_project_mismatch")
        source = self._sqlite_sources.get(identity)
        if source is None:
            # The exact key lookup pins just this composer and its bubbles in
            # one read-only transaction; never re-export every global session.
            sources = enumerate_source_records(
                identity[0], session_id=session_id, project_root=self.project_root,
                memberships=({session_id: owner} if identity[0].parent.name == "globalStorage" else None),
            )
            if len(sources) != 1:
                raise CursorHistoryError("cursor_sqlite_selected_source_unreadable")
            source = sources[0]
            if source.owner != owner or self._current_sqlite_owner(identity[0], session_id) != owner:
                raise CursorHistoryError("cursor_sqlite_ownership_changed")
            self._sqlite_sources[identity] = source
        # A WAL/sidecar may appear while the selected transaction is read.
        # Keep the listed record's shared dependency list current for previews.
        metadata["metadata_paths"][:] = metadata_dependency_paths(identity[0], self._metadata_databases)
        return source

    def list_sessions(
        self,
        project_name: str | None = None,
        *,
        min_size_kb: int = 0,
        limit: int | None = None,
        issues: list[Issue] | None = None,
    ) -> list[SessionRecord]:
        del project_name
        self._sqlite_metadata = {}
        self._jsonl_metadata = {}
        if self._read_jsonl and not self.projects_dir.exists():
            self._append_issue(
                issues,
                level="warning",
                code="projects_dir_missing",
                message=f"Cursor projects directory does not exist: {self.projects_dir}",
                path=self.projects_dir,
            )
        project_dirs = (
            self._matching_project_dirs(issues=issues)
            if self._read_jsonl and self.projects_dir.exists() else []
        )
        sessions: list[SessionRecord] = []
        for project_dir in project_dirs:
            transcript_dir = project_dir / "agent-transcripts"
            if not transcript_dir.is_dir():
                continue
            for session in list_session_files(
                transcript_dir,
                min_size_kb=min_size_kb,
                pattern="*/*.jsonl",
                issues=issues,
            ):
                session["cursor_project_dir"] = str(project_dir)
                sessions.append(session)

        self._sqlite_sources = {}
        seen: set[tuple[Path, str, bytes]] = set()
        databases = discover_sqlite_databases() if self._discover_native else (self.sqlite_databases or ())
        databases = tuple(path.absolute() for path in databases)
        memberships = workspace_memberships(databases)
        for database in databases:
            for source in enumerate_source_records(
                database, project_root=self.project_root, issues=issues,
                memberships=(memberships.get(database.parent.parent, {})
                             if database.parent.name == "globalStorage" else None),
            ):
                identity = (source.owner or source.database, source.session_id, source.raw_bytes)
                if identity in seen:
                    continue
                seen.add(identity)
                self._sqlite_sources[(source.database, source.session_id)] = source
                if len(source.raw_bytes) < min_size_kb * 1024:
                    continue
                sessions.append({
                    "path": source.database, "name": source.session_id,
                    "session_id": source.session_id, "source_kind": "cursor_sqlite",
                    "source_status": "readable",
                    **({"cwd": str(source.owner)} if source.owner is not None else {}),
                    "size_bytes": len(source.raw_bytes),
                    "size_kb": len(source.raw_bytes) / 1024,
                    "mtime_ns": source.mtime_ns,
                    "mtime": datetime.fromtimestamp(source.mtime_ns / 1e9, tz=timezone.utc),
                })
        ordered = sorted(sessions, key=self._session_sort_key, reverse=True)
        if limit is not None:
            return ordered[:limit]
        return ordered

    def session_to_observation(
        self,
        session_path: Path,
        session_id: str,
        project_name: str | None = None,
        *,
        issues: list[Issue] | None = None,
    ) -> Observation:
        source = self._selected_sqlite_source(session_path, session_id)
        if source is not None:
            return self._sqlite_observation(source, project_name)
        if session_path.suffix.lower() != ".jsonl":
            raise ValueError("Cursor SQLite source not pinned; enumerate before reading")
        turns = parse_cursor_jsonl_session(
            session_path,
            issues=issues,
        )

        lines = [f"# Cursor Session: {session_id}"]
        for i, turn in enumerate(turns, 1):
            lines.append(f"\n## Turn {i}")
            if turn.get("user"):
                lines.append(f"\nUser: {turn['user']}")
            if turn.get("assistant"):
                for resp in turn["assistant"]:
                    lines.append(f"\nAssistant: {resp}")
            if turn.get("tools"):
                tool_names = [t["name"] for t in turn["tools"]]
                lines.append(f"\nTools: {', '.join(tool_names)}")

        raw_content = "\n".join(lines)

        metadata: dict[str, Any] = {
            "project_name": project_name,
            "cursor_projects_dir": str(self.projects_dir),
        }
        if self.project_root is not None:
            metadata["project_root"] = str(self.project_root)

        return Observation(
            id=str(uuid4()),
            session_id=session_id,
            client="cursor",
            raw_content=raw_content,
            content_type="transcript",
            timestamp=datetime.fromtimestamp(
                session_path.stat().st_mtime, tz=timezone.utc
            ),
            metadata=metadata,
            tags=["session", "cursor"],
        )

    async def sync_session(
        self,
        session_path: Path,
        session_id: str,
        project_name: str,
        *,
        issues: list[Issue] | None = None,
    ) -> TranscriptSyncResult:
        """Capture exact source bytes and upsert the derived observation."""

        if self.backend is None:
            raise RuntimeError(
                "CursorAdapter.sync_session requires an initialized backend"
            )
        source = self._selected_sqlite_source(session_path, session_id)
        if source is not None:
            return await self.sync_sqlite_source(source, project_name)
        if session_path.suffix.lower() != ".jsonl":
            raise ValueError("Cursor SQLite source not pinned; enumerate before syncing")
        native_bytes = session_path.read_bytes()
        source_text = native_bytes.decode("utf-8-sig", errors="replace")
        observation = self.session_to_observation(
            session_path,
            session_id,
            project_name,
            issues=issues,
        )
        project_root = self.project_root or Path.cwd()
        return await persist_session_snapshot(
            self.backend,
            observation,
            project_name=project_name,
            project_root=str(project_root),
            client="cursor",
            session_id=session_id,
            source_kind="jsonl",
            source_uri=source_uri_from_path(session_path),
            source_text=source_text,
            raw_bytes=native_bytes,
            mtime_ns=session_path.stat().st_mtime_ns,
            sequence_count=len(source_text.splitlines()),
            parser_version="cursor-jsonl-v1",
        )

    @staticmethod
    def _sqlite_observation(
        source: CursorSQLiteSource, project_name: str | None,
    ) -> Observation:
        messages = cursor_export_messages(read_pinned_source(source), source.session_id)
        rendering = "\n\n".join(
            ("User: " if message["role"] == "user" else "Assistant: " if message["role"] == "assistant"
             else "Assistant: [Unattributed native record] ") + message["content"]
            for message in messages
        )
        return Observation(
            id=str(uuid4()), session_id=source.session_id, client="cursor",
            raw_content=rendering,
            content_type="transcript",
            timestamp=datetime.fromtimestamp(source.mtime_ns / 1e9, tz=timezone.utc),
            metadata={"project_name": project_name, "project_root": str(source.owner) if source.owner else ""},
            tags=["session", "cursor"],
        )

    def read_session_source(self, path: Path, session_id: str) -> dict[str, Any]:
        """Read listed SQLite bytes pinned at enumeration, or exact JSONL bytes.

        Native DB reads require metadata or full listing on this instance first. Unknown
        ownership is [] and never inferred from a basename, slug, or message.
        JSONL ownership is left to the main thread's structured metadata reader.
        """
        source = self._selected_sqlite_source(path, session_id)
        if source is not None:
            raw = read_pinned_source(source)
            cleanup_search_sha256 = None
            index = source.database.with_name("conversation-search.db")
            if (source.cleanup_primary_sha256 and source.database.parent.name == "globalStorage"
                    and index.is_file() and index.resolve() == index):
                from harness_mem.adapters.cursor.search_cleanup import search_rows_sha256, select_search_rows
                from harness_mem.adapters.cursor.sqlite_history import _read_db
                try:
                    with _read_db(index) as search:
                        selected = select_search_rows(search, session_id)
                        if selected is not None:
                            cleanup_search_sha256 = search_rows_sha256(selected)
                except (OSError, ValueError, sqlite3.Error):
                    # Search cleanup evidence is optional for reading history.
                    pass
            return {
                "raw_bytes": raw, "source_text": raw.decode("utf-8"),
                "source_uri": source.source_uri,
                "project_roots": [str(source.owner)] if source.owner is not None else [],
                "source_kind": "cursor_sqlite", "parser_version": "cursor-sqlite-v1",
                "readability": source.readability, "archive_state": source.archive_state,
                "cursor_cleanup_primary_sha256": source.cleanup_primary_sha256,
                "cursor_cleanup_search_sha256": cleanup_search_sha256,
            }
        if path.suffix.lower() != ".jsonl":
            raise ValueError("Cursor SQLite source not pinned; enumerate before reading")
        expected_roots = self._jsonl_metadata.get((path.absolute(), session_id))
        if expected_roots is not None and self._jsonl_roots(path) != expected_roots:
            raise ValueError("cursor_jsonl_ownership_changed")
        raw = path.read_bytes()
        if expected_roots is not None and self._jsonl_roots(path) != expected_roots:
            raise ValueError("cursor_jsonl_ownership_changed")
        return {
            "raw_bytes": raw, "source_text": raw.decode("utf-8-sig", errors="strict"),
            "source_uri": source_uri_from_path(path), "project_roots": [],
            "source_kind": "jsonl", "parser_version": "cursor-jsonl-v1",
        }

    async def sync_sqlite_source(
        self, source: CursorSQLiteSource, project_name: str,
    ) -> TranscriptSyncResult:
        """Persist an explicitly selected pinned record through the shared gate."""
        if self.backend is None:
            raise RuntimeError("Cursor SQLite sync requires an initialized backend")
        if source.owner is None:
            raise ValueError("Cursor SQLite project ownership unknown")
        if self.project_root is not None and source.owner != self.project_root.resolve():
            raise ValueError("Cursor SQLite project ownership mismatch")
        raw = read_pinned_source(source)
        return await persist_session_snapshot(
            self.backend, self._sqlite_observation(source, project_name),
            project_name=project_name, project_root=str(source.owner), client="cursor",
            session_id=source.session_id, source_kind="cursor_sqlite",
            source_uri=source.source_uri, source_text=raw.decode("utf-8"), raw_bytes=raw,
            mtime_ns=source.mtime_ns, sequence_count=source.record_count,
            parser_version="cursor-sqlite-v1",
        )

    async def ingest(
        self,
        project_name: str | None = None,
        limit: int | None = None,
        min_size_kb: int = 0,
    ) -> dict[str, Any]:
        warnings: list[Issue] = []
        sessions = self.list_sessions(
            project_name=project_name,
            min_size_kb=min_size_kb,
            issues=warnings,
        )

        if self.backend is None:
            raise RuntimeError("CursorAdapter.ingest requires an initialized backend")
        if not project_name:
            raise ValueError("project_name is required for Cursor ingest")

        async def sync_one(session: SessionRecord) -> TranscriptSyncResult:
            return await self.sync_session(
                session["path"],
                session["session_id"],
                project_name,
                issues=warnings,
            )

        scan = await sync_sessions_fairly(
            self.backend.transcript_store,
            project_name=project_name,
            client="cursor",
            source_root=self.projects_dir,
            sessions=sessions,
            change_limit=limit,
            sync_session=sync_one,
        )
        for failure in scan.failures:
            session_id = failure.session["session_id"]
            self._append_issue(
                warnings,
                level="error",
                code="session_ingest_failed",
                message=f"Failed to ingest Cursor session {session_id}: {failure.error}",
                path=failure.session["path"],
                session_id=session_id,
            )

        return {
            "project_name": project_name,
            "sessions_found": len(sessions),
            "sessions_scanned": scan.sessions_scanned,
            "ingested": scan.ingested,
            "updated": scan.updated,
            "unchanged": scan.unchanged,
            "errors": len(scan.failures),
            "scan_frontier": scan.frontier.to_dict(),
            "warnings": warnings,
        }

    def _matching_project_dirs(
        self, *, issues: list[Issue] | None = None
    ) -> list[Path]:
        all_dirs = [
            path
            for path in self.projects_dir.iterdir()
            if path.is_dir() and (path / "agent-transcripts").is_dir()
        ]
        if self.project_root is None:
            return all_dirs

        target_root = self.project_root
        candidate_names = {
            _normalize_token(value)
            for value in cursor_project_name_candidates_from_path(
                self.project_root_text or target_root
            )
        }
        matched = [
            path for path in all_dirs if _normalize_token(path.name) in candidate_names
        ]
        if matched:
            return matched

        fallback_matches: list[Path] = []
        for project_dir in all_dirs:
            if self._project_dir_mentions_root(
                project_dir,
                target_root,
                root_text=self.project_root_text,
            ):
                fallback_matches.append(project_dir)
        if fallback_matches:
            return fallback_matches

        self._append_issue(
            issues,
            level="warning",
            code="cursor_project_not_found",
            message=f"No Cursor project directory matched workspace root {target_root}",
            path=target_root,
        )
        return []

    @staticmethod
    def _project_dir_mentions_root(
        project_dir: Path,
        project_root: Path,
        *,
        root_text: str | None = None,
    ) -> bool:
        native_text = root_text or str(project_root)
        variants = _cursor_path_variants(root_text=native_text)
        transcript_dir = project_dir / "agent-transcripts"
        for session_file in transcript_dir.glob("*/*.jsonl"):
            try:
                text = session_file.read_text(
                    encoding="utf-8-sig", errors="replace"
                ).lower()
            except OSError:
                continue
            if any(variant in text for variant in variants):
                return True
        return False

    @staticmethod
    def _session_sort_key(session: SessionRecord) -> datetime:
        return session_sort_key(session)

    @staticmethod
    def _append_issue(
        issues: list[Issue] | None,
        *,
        level: str,
        code: str,
        message: str,
        path: Path | None = None,
        session_id: str | None = None,
    ) -> None:
        if issues is None:
            return
        issue: Issue = {
            "level": level,
            "code": code,
            "message": message,
        }
        if path is not None:
            issue["path"] = str(path)
        if session_id is not None:
            issue["session_id"] = session_id
        issues.append(issue)


def cursor_project_name_candidates_from_path(path: Path | str) -> list[str]:
    drive, parts = _cursor_path_parts(path)
    root_name = parts[-1] if parts else Path(str(path)).name
    safe_parts = [
        re.sub(r"[^A-Za-z0-9]+", "-", part).strip("-")
        for part in parts
        if part not in {"\\", "/"} and part.strip("\\/")
    ]
    slug = "-".join(part for part in safe_parts if part)

    candidates = [root_name]
    if drive and slug:
        candidates.append(f"{drive}-{slug}")
    elif slug:
        candidates.append(slug)

    if drive and root_name:
        candidates.append(f"{drive}-{root_name}")

    unique: list[str] = []
    for candidate in candidates:
        cleaned = candidate.strip("-")
        if cleaned and cleaned not in unique:
            unique.append(cleaned)
    return unique


def _normalize_token(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _normalize_cursor_project_root(path: Path) -> Path:
    raw = str(path)
    if _looks_like_windows_absolute_path(raw):
        return path
    return normalize_project_root(path.expanduser())


def _looks_like_windows_absolute_path(value: str) -> bool:
    return bool(re.match(r"^[A-Za-z]:[\\/]", value))


def _cursor_path_parts(path: Path | str) -> tuple[str, list[str]]:
    raw = str(path).strip()
    if _looks_like_windows_absolute_path(raw):
        normalized = raw.replace("\\", "/")
        drive = normalized[0].lower()
        suffix = normalized[2:].lstrip("/")
        parts = [part for part in suffix.split("/") if part]
        return drive, parts

    root = normalize_project_root(Path(raw).expanduser())
    resolved = root.expanduser().resolve()
    drive = resolved.drive.rstrip(":").lower()
    parts = list(resolved.parts)
    if drive and parts:
        parts = parts[1:]
    cleaned_parts = [
        part for part in parts if part not in {"\\", "/"} and part.strip("\\/")
    ]
    return drive, cleaned_parts


def _cursor_path_variants(*, root_text: str) -> set[str]:
    normalized = root_text.replace("\\", "/").strip()
    variants = {
        root_text.lower(),
        root_text.replace("\\", "\\\\").lower(),
        normalized.lower(),
    }
    if _looks_like_windows_absolute_path(root_text):
        variants.add(root_text.replace("/", "\\").lower())
        variants.add(root_text.replace("/", "\\\\").lower())
    return {variant for variant in variants if variant}
