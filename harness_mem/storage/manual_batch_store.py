"""Temporary manual-batch references, never knowledge or completion evidence.

Selection is sorted by (client, session_id, source_id, source_revision). Each
input dictionary contains those four strings and optionally reference_id.
There is no session-count cap. States describe orchestration only: active,
paused, or stopped for a batch; selected, bound or failed for a reference.
Paused is a user hold. Stopped is an integrity hold and cannot be toggled back
to active. Failures remain until explicit retry on an active batch. Loading a
legacy active or stopped manifest does not rewrite it. The runtime marker is diagnostic only. Source revision and job
bindings determine whether an operation may continue.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Iterator
from uuid import UUID, uuid4

from harness_mem.core.schemas.session_distill import SessionDistillJob
from harness_mem.core.schemas.transcript import TranscriptSourceRevision
from harness_mem.transcript_chunking import transcript_source_id


_REFERENCE_FIELDS = ("client", "session_id", "source_id", "source_revision")


def frozen_source_matches(job: SessionDistillJob, revision: TranscriptSourceRevision | None,
                          reference: dict, *, metadata_hint: bool = False) -> bool:
    if (revision is None or revision.project_name != job.project_name
            or revision.project_root != job.project_root
            or revision.client != job.client or revision.session_id != job.session_id
            or reference["client"] != job.client or reference["session_id"] != job.session_id):
        return False
    if metadata_hint and str(reference["source_revision"]).startswith("metadata:"):
        locators = {revision.source_uri, revision.metadata.get("native_source_uri", ""),
                    *revision.metadata.get("native_source_aliases", [])}
        return any(reference["source_id"] == transcript_source_id(
            client=job.client, project_name="metadata-source", session_id=job.session_id, source_uri=locator,
        ) for locator in locators if locator)
    return (job.source_id == reference["source_id"] and job.source_revision == reference["source_revision"]
            or metadata_hint and job.source_id == reference["source_id"]
            and f"sha256:{revision.raw_sha256}" == reference["source_revision"])


def _project_revision_matches(job: SessionDistillJob, revision: TranscriptSourceRevision | None,
                              reference: dict) -> bool:
    """Exact project revision match used by frozen ownership, not session identity."""

    if (revision is None or revision.project_name != job.project_name
            or _scope(job.project_name, revision.project_root)[1] != _scope(job.project_name, job.project_root)[1]
            or revision.client != job.client or revision.session_id != job.session_id):
        return False
    return (reference["client"] == job.client and reference["session_id"] == job.session_id
            and (job.source_id == reference["source_id"] and job.source_revision == reference["source_revision"]
                 or f"sha256:{revision.raw_sha256}" == reference["source_revision"]))


def _same_locator(job: SessionDistillJob, reference: dict) -> bool:
    """One native source, not merely the same client session id."""

    return (reference["client"] == job.client and reference["session_id"] == job.session_id
            and reference["source_id"] == job.source_id)


def _batch_claim(manifest: dict, job: SessionDistillJob, revision: TranscriptSourceRevision | None,
                 *, device_scope: bool) -> str:
    """Return covered, narrowed, or none for one frozen manifest.

    An unbound selection still reserves its own source locator. Binding one
    locator covers only that captured revision; a later revision of that same
    locator is narrowed away. Another still-unbound locator keeps its
    reservation even when the client session id matches. A user pause and an
    integrity stop both keep this decision. ``manual_only`` is not consulted.
    """

    bindings = manifest["bindings"]
    skipped = manifest.get("skipped") or {}
    validated = manifest.get("validated") or {}
    covered = False
    narrowed = False
    for reference in manifest["sessions"]:
        reference_id = reference["reference_id"]
        if reference_id in skipped:
            continue
        bound = reference_id in bindings
        if device_scope:
            target = validated.get(reference_id, reference) if bound else reference
            if frozen_source_matches(job, revision, target, metadata_hint=not bound):
                covered = True
                continue
            if bound and _same_locator(job, target):
                narrowed = True
            continue
        if _project_revision_matches(job, revision, reference):
            covered = True
            continue
        if bound and _same_locator(job, reference):
            narrowed = True
    if covered:
        return "covered"
    if narrowed:
        return "narrowed"
    return "none"


def _text(value: object, field: str, limit: int = 1024) -> str:
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or len(value) > limit or any(ord(c) < 32 for c in value)):
        raise ValueError(f"invalid {field}")
    return value


def _scope(project_name: str, project_root: str, *, scope: str = "project") -> tuple[str, str]:
    name = _text(project_name, "project_name")
    if scope == "all":
        if project_root != "":
            raise ValueError("a device selection has no directory owner")
        return name, ""
    if scope != "project":
        raise ValueError("invalid batch scope")
    root = Path(project_root)
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("project_root must be absolute and traversal-free")
    return name, os.path.normcase(str(root.resolve()))


def _selection(sessions: list[dict]) -> list[dict]:
    if not isinstance(sessions, list) or not sessions:
        raise ValueError("sessions must be a nonempty list")
    selected = []
    identities: set[tuple[str, ...]] = set()
    references: set[str] = set()
    for item in sessions:
        if not isinstance(item, dict) or set(item) - {*_REFERENCE_FIELDS, "reference_id"}:
            raise ValueError("selection must contain references only")
        identity = tuple(_text(item.get(key), key) for key in _REFERENCE_FIELDS)
        reference = item.get("reference_id")
        if reference is None:
            reference = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        reference = _text(reference, "reference_id")
        if identity in identities or reference in references:
            raise ValueError("duplicate selection or reference_id")
        identities.add(identity)
        references.add(reference)
        selected.append(dict(zip(_REFERENCE_FIELDS, identity), reference_id=reference))
    return sorted(selected, key=lambda row: tuple(row[key] for key in _REFERENCE_FIELDS))


def _completed_references(values: list[str], sessions: list[dict]) -> list[str]:
    """Freeze prior completion attribution without copying prior job results."""
    if not isinstance(values, list):
        raise ValueError("already_completed must be a list")
    references = {_text(value, "already_completed reference_id") for value in values}
    if references - {row["reference_id"] for row in sessions}:
        raise ValueError("already_completed must be a subset of selection")
    return sorted(references)


class ManualBatchStore:
    """One overwritten JSON manifest per batch; no append log or content copies.

    Construction and load are read-only. Missing loads raise FileNotFoundError;
    invalid scope, schema, selection or rebinding raises ValueError. Unknown
    reference IDs raise KeyError. OS locks serialize independent instances and
    processes and are released on process exit. Lock files contain no history.
    """

    def __init__(self, data_dir: Path):
        self._data_dir = Path(data_dir).resolve()
        self.root = self._data_dir / "manual-batches"

    def _path(self, batch_id: str) -> Path:
        if not isinstance(batch_id, str) or str(UUID(batch_id)) != batch_id:
            raise ValueError("batch_id must be a canonical UUID")
        if self.root.resolve() != self.root:
            raise ValueError("manual-batches must not redirect outside its directory")
        path = self.root / f"{batch_id}.json"
        if path.is_symlink() or path.resolve().parent != self.root:
            raise ValueError("manifest path must not redirect")
        return path

    def read_scope(self, batch_id: str) -> tuple[str, Path | None]:
        """Recover the already frozen scope without asking for a directory."""
        payload = json.loads(self._path(batch_id).read_text(encoding="utf-8"))
        name, root = _scope(payload.get("project_name"), payload.get("project_root"), scope=payload.get("scope", "project"))
        # Reuse every existing manifest validation, not an unvalidated header.
        self._validated(payload, batch_id, name, root)
        return name, Path(root) if root else None

    def list_batches(self, *, project_root: str | None = None,
                     project_name: str | None = None, scope: str = "project") -> list[dict]:
        """Read validated manifests in exactly one project or device scope.

        No lock, directory, lease or manifest is created by discovery. A project
        name is an optional filter: the persisted name may differ from today's
        automatically inferred directory label.
        """
        if scope not in {"project", "all"}:
            raise ValueError("invalid batch scope")
        if scope == "all":
            if project_root is not None:
                raise ValueError("a device selection has no directory owner")
            wanted_root = ""
        else:
            _, wanted_root = _scope(project_name or "discovery", project_root or "")
        if not self.root.exists():
            return []
        if self.root.resolve() != self.root:
            raise ValueError("manual-batches must not redirect outside its directory")
        found = []
        for path in sorted(self.root.glob("*.json")):
            header = json.loads(self._path(path.stem).read_text(encoding="utf-8"))
            if not isinstance(header, dict):
                raise ValueError("invalid manifest schema")
            if header.get("scope", "project") != scope:
                continue
            name, root = _scope(header.get("project_name"), header.get("project_root"), scope=scope)
            if root != wanted_root or project_name is not None and name != project_name:
                continue
            found.append(self._validated(header, path.stem, name, root))
        return found

    def owns_job(self, job: SessionDistillJob, revision: TranscriptSourceRevision | None) -> bool:
        """Own a job only when a frozen selection or its captured revision matches.

        ``manual_only`` still protects an explicit reservation that no batch has
        narrowed to a different revision. It does not by itself keep every later
        revision of a bound conversation out of automatic learning. Unbound
        selections and stopped batches still cover the revision they actually
        selected. Legacy manifests are read, not rewritten.
        """

        narrowed = False
        for manifest in self._job_manifests(job):
            if job.id in manifest["bindings"].values():
                return True
            claim = _batch_claim(manifest, job, revision, device_scope=manifest.get("scope") == "all")
            if claim == "covered":
                return True
            narrowed |= claim == "narrowed"
        return bool(job.manual_only) and not narrowed

    def _job_manifests(self, job: SessionDistillJob, *, bound_or_paused: bool = False) -> Iterator[dict]:
        """Read each applicable manifest once. Never reuse it across operations."""
        for path in sorted(self.root.glob("*.json")):
            header = json.loads(self._path(path.stem).read_text(encoding="utf-8"))
            if not isinstance(header, dict):
                raise ValueError("invalid manifest schema")
            device = header.get("scope") == "all"
            if not device and (header.get("project_name") != job.project_name
                               or _scope(job.project_name, header.get("project_root", ""))[1]
                               != _scope(job.project_name, job.project_root)[1]):
                continue
            if (bound_or_paused and header.get("state") != "paused"
                    and job.id not in (header.get("bindings") or {}).values()):
                continue
            yield self._validated(header, path.stem, header["project_name"] if device else job.project_name,
                                  "" if device else job.project_root)

    def bindings_and_pause(self, job: SessionDistillJob, revision: TranscriptSourceRevision | None):
        """A paused selection may cover this revision even before it is bound."""
        bindings = []
        paused = False
        for manifest in self._job_manifests(job, bound_or_paused=True):
            refs = [ref for ref, identity in manifest["bindings"].items() if identity == job.id]
            bindings.extend((self, manifest, ref) for ref in refs)
            if manifest["state"] == "paused" and (refs or _batch_claim(
                manifest, job, revision, device_scope=manifest.get("scope") == "all"
            ) == "covered"):
                paused = True
        return bindings, paused

    def owning_pause(self, job: SessionDistillJob, revision: TranscriptSourceRevision | None) -> bool:
        return self.bindings_and_pause(job, revision)[1]

    def create(self, project_name: str, project_root: str, sessions: list[dict],
               runtime_fingerprint: str | None = None,
               already_completed: list[str] | None = None, *, scope: str = "project",
               archived_only: bool = False) -> dict:
        name, root = _scope(project_name, project_root, scope=scope)
        selection = _selection(sessions)
        if runtime_fingerprint is not None:
            _text(runtime_fingerprint, "runtime_fingerprint")
        completed = _completed_references(
            [] if already_completed is None else already_completed, selection,
        )
        batch_id = str(uuid4())
        payload = {
            "version": 2 if scope == "all" else 1, "batch_id": batch_id, "project_name": name,
            "project_root": root, "state": "active", "sessions": selection,
            "bindings": {}, "failures": {},
            "runtime_fingerprint": runtime_fingerprint,
            "already_completed": completed,
            **({"archived_only": True} if archived_only else {}),
            **({"scope": "all", "started_at": datetime.now(timezone.utc).isoformat(), "skipped": {}, "validated": {}} if scope == "all" else {}),
        }
        path = self._path(batch_id)
        self.root.mkdir(parents=True, exist_ok=True)
        with self._locked(path):
            if path.exists():
                raise FileExistsError(path)
            self._write(path, payload)
        return payload

    def load(self, batch_id: str, project_name: str, project_root: str) -> dict:
        payload = json.loads(self._path(batch_id).read_text(encoding="utf-8"))
        return self._validated(payload, batch_id, project_name, project_root)

    @staticmethod
    def _validated(payload: dict, batch_id: str, project_name: str, project_root: str) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("invalid manifest schema")
        device_scope = payload.get("version") == 2 and payload.get("scope") == "all"
        name, root = _scope(project_name, project_root, scope="all" if device_scope else "project")
        # Original v1 manifests have no fingerprint. Normalize only in memory;
        # loading never rewrites the file or invents a runtime identity.
        payload.setdefault("runtime_fingerprint", None)
        payload.setdefault("already_completed", [])
        expected_fields = {
            "version", "batch_id", "project_name", "project_root", "state",
            "sessions", "bindings", "failures", "runtime_fingerprint",
            "already_completed",
        }
        if device_scope:
            expected_fields.update({"scope", "started_at", "skipped", "validated"})
        if payload.get("archived_only") is True:
            expected_fields.add("archived_only")
        if set(payload) != expected_fields:
            raise ValueError("invalid manifest schema")
        if payload["runtime_fingerprint"] is not None:
            _text(payload["runtime_fingerprint"], "runtime_fingerprint")
        if type(payload["version"]) is not int or payload["version"] != (2 if device_scope else 1):
            raise ValueError("unsupported manifest version")
        if (payload["batch_id"] != batch_id or payload["project_name"] != name
                or payload["project_root"] != root):
            raise ValueError("manifest scope mismatch")
        if payload["state"] not in ("active", "paused", "stopped"):
            raise ValueError("invalid batch state")
        if _selection(payload["sessions"]) != payload["sessions"]:
            raise ValueError("invalid frozen selection")
        if _completed_references(payload["already_completed"], payload["sessions"]) != (
            payload["already_completed"]
        ):
            raise ValueError("already_completed must be sorted and unique")
        ids = {row["reference_id"] for row in payload["sessions"]}
        if device_scope:
            started_at = datetime.fromisoformat(_text(payload["started_at"], "started_at"))
            if started_at.tzinfo is None:
                raise ValueError("batch start time must include a timezone")
            if not isinstance(payload["skipped"], dict) or set(payload["skipped"]) - ids:
                raise ValueError("invalid skipped references")
            if any(reason not in {"empty_source", "empty_draft", "excluded"} for reason in payload["skipped"].values()):
                raise ValueError("invalid skip reason")
        for field in ("bindings", "failures"):
            values = payload[field]
            if not isinstance(values, dict) or set(values) - ids:
                raise ValueError(f"invalid {field}")
            for value in values.values():
                _text(value, field)
        jobs = list(payload["bindings"].values())
        if len(jobs) != len(set(jobs)):
            raise ValueError("job bound to multiple references")
        if device_scope and set(payload["skipped"]).intersection(payload["bindings"]):
            raise ValueError("a skipped source cannot own a job")
        if device_scope:
            if not isinstance(payload["validated"], dict) or set(payload["validated"]) != set(payload["bindings"]):
                raise ValueError("each device binding requires a validated immutable reference")
            for reference in payload["validated"].values():
                if _selection([reference]) != [reference] or not reference["source_revision"].startswith("sha256:"):
                    raise ValueError("invalid validated source reference")
        return payload

    def record_skip(self, batch_id: str, project_name: str, reference_id: str, reason: str) -> dict:
        if reason not in {"empty_source", "empty_draft", "excluded"}:
            raise ValueError("invalid skip reason")
        return self._update(batch_id, project_name, "", reference_id, skip_reason=reason)

    def mark_already_completed(self, batch_id: str, project_name: str, project_root: str, reference_id: str) -> dict:
        return self._update(batch_id, project_name, project_root, reference_id, already_completed=True)

    def bind_job(self, batch_id: str, project_name: str, project_root: str,
                 reference_id: str, job_id: str, *, source_reference: dict | None = None,
                 previous_job_id: str | None = None) -> dict:
        job_id = _text(job_id, "job_id")
        return self._update(batch_id, project_name, project_root, reference_id,
                            job_id=job_id, source_reference=source_reference, previous_job_id=previous_job_id)

    def record_failure(self, batch_id: str, project_name: str, project_root: str,
                       reference_id: str, reason: str, stop_batch: bool = False) -> dict:
        """Retain the first failure, allowing an atomic escalation to stopped.

        A different reason still rejects ordinary updates; stop_batch preserves
        the existing reason and escalates even when the new reason differs.
        """
        reason = _text(reason, "reason")
        if type(stop_batch) is not bool:
            raise ValueError("stop_batch must be boolean")
        return self._update(batch_id, project_name, project_root, reference_id,
                            reason=reason, stop_batch=stop_batch)

    def pause(self, batch_id: str, project_name: str, project_root: str) -> dict:
        """Hold an active batch without clearing failures, bindings, or selection."""

        return self._set_user_hold(batch_id, project_name, project_root, paused=True)

    def resume_paused(self, batch_id: str, project_name: str, project_root: str) -> dict:
        """Continue a user pause. An integrity stop stays stopped."""

        return self._set_user_hold(batch_id, project_name, project_root, paused=False)

    def _set_user_hold(self, batch_id: str, project_name: str, project_root: str, *, paused: bool) -> dict:
        self.load(batch_id, project_name, project_root)
        path = self._path(batch_id)
        with self._locked(path):
            payload = self.load(batch_id, project_name, project_root)
            if payload["state"] == "stopped":
                raise ValueError("batch is stopped")
            target = "paused" if paused else "active"
            if payload["state"] != target and payload["state"] in {"active", "paused"}:
                payload["state"] = target
                self._write(path, payload)
            return payload

    def retry_verified_handoff(self, checked: dict) -> dict:
        """An explicit retry may clear only the exact stop inspected by the caller."""
        path = self._path(checked["batch_id"])
        with self._locked(path):
            payload = self.load(checked["batch_id"], checked["project_name"], checked["project_root"])
            reasons = set(payload["failures"].values())
            if (payload != checked or payload["state"] != "stopped"
                    or "completed_job_needs_verification" not in reasons
                    or reasons - {"completed_job_needs_verification", "selected_source_unreadable"}):
                raise ValueError("batch_stopped")
            payload["state"] = "active"
            payload["failures"] = {}
            self._write(path, payload)
            return payload

    def retry_failures(self, batch_id: str, project_name: str, project_root: str) -> dict:
        """Clear failures only for an explicit user retry of an active batch."""
        self.load(batch_id, project_name, project_root)
        path = self._path(batch_id)
        with self._locked(path):
            payload = self.load(batch_id, project_name, project_root)
            if payload["state"] != "active":
                raise ValueError("batch is stopped" if payload["state"] == "stopped" else "batch is paused")
            if payload["failures"]:
                payload["failures"] = {}
                self._write(path, payload)
            return payload

    def _update(self, batch_id: str, project_name: str, project_root: str,
                reference_id: str, *, job_id: str | None = None,
                reason: str | None = None, stop_batch: bool = False,
                skip_reason: str | None = None, already_completed: bool = False,
                source_reference: dict | None = None, previous_job_id: str | None = None) -> dict:
        # Reject missing or foreign manifests before creating a lock file.
        self.load(batch_id, project_name, project_root)
        path = self._path(batch_id)
        with self._locked(path):
            payload = self.load(batch_id, project_name, project_root)
            if reference_id not in {row["reference_id"] for row in payload["sessions"]}:
                raise KeyError(reference_id)
            before = json.dumps(payload, sort_keys=True)
            if job_id is not None:
                if reference_id in payload.get("skipped", {}):
                    raise ValueError("source was skipped in this selection")
                existing = payload["bindings"].get(reference_id)
                if previous_job_id is not None and (payload["state"] != "active"
                        or reference_id in payload["failures"] or existing not in (previous_job_id, job_id)):
                    raise ValueError("retry requires the original binding in an active batch")
                if existing is not None and existing != job_id and previous_job_id is None:
                    raise ValueError("reference cannot be rebound")
                if existing != job_id:
                    if payload["state"] != "active":
                        raise ValueError("batch is stopped" if payload["state"] == "stopped" else "batch is paused")
                    if job_id in payload["bindings"].values():
                        raise ValueError("job already bound to another reference")
                    payload["bindings"][reference_id] = job_id
                if payload.get("scope") == "all":
                    if source_reference is None or _selection([source_reference]) != [source_reference]:
                        raise ValueError("device job requires a validated source reference")
                    previous_reference = payload["validated"].get(reference_id)
                    if previous_reference is not None and previous_reference != source_reference:
                        raise ValueError("validated source cannot be rebound")
                    payload["validated"][reference_id] = source_reference
            if reason is not None:
                existing = payload["failures"].get(reference_id)
                if existing is not None and existing != reason and not stop_batch:
                    raise ValueError("unresolved failure cannot be overwritten")
                payload["failures"].setdefault(reference_id, reason)
            if skip_reason is not None:
                if payload.get("scope") != "all" or reference_id in payload["bindings"] or reference_id in payload["failures"]:
                    raise ValueError("source cannot be skipped")
                existing = payload["skipped"].get(reference_id)
                if existing is not None and existing != skip_reason:
                    raise ValueError("skip decision cannot be overwritten")
                payload["skipped"][reference_id] = skip_reason
            if already_completed:
                payload["already_completed"] = sorted({*payload["already_completed"], reference_id})
            if stop_batch:
                payload["state"] = "stopped"
            if before != json.dumps(payload, sort_keys=True):
                self._write(path, payload)
            return payload

    @staticmethod
    @contextmanager
    def _locked(path: Path) -> Iterator[None]:
        lock_path = path.with_suffix(".lock")
        if lock_path.is_symlink():
            raise ValueError("lock path must not redirect")
        with lock_path.open("a+b") as stream:
            deadline = time.monotonic() + 10
            while True:
                try:
                    if sys.platform == "win32":
                        import msvcrt

                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("manual batch lock timed out") from None
                    time.sleep(0.01)
            try:
                yield
            finally:
                if sys.platform == "win32":
                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _write(path: Path, payload: dict) -> None:
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            deadline = time.monotonic() + 10
            while True:
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError as exc:
                    # Windows readers can briefly deny delete-sharing while
                    # loading the old manifest. Keep the writer lock and old
                    # file intact; retry only this atomic publication step.
                    if (sys.platform != "win32" or getattr(exc, "winerror", None) not in {5, 32, 33}
                            or time.monotonic() >= deadline):
                        raise
                    time.sleep(0.01)
        finally:
            temporary.unlink(missing_ok=True)


__all__ = ["ManualBatchStore"]
