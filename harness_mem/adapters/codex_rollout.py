"""Transport for native Codex JSONL. File identities always use on-disk bytes."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import zstandard as zstd


class InvalidRolloutCompression(OSError):
    """The Zstandard stream failed verification, distinct from an I/O error."""


def is_compressed_rollout(path: Path) -> bool:
    return path.name.lower().endswith((".jsonl.zst", ".jsonl.zstd"))


def is_rollout_path(path: Path) -> bool:
    return path.name.startswith("rollout-") and (path.suffix.lower() == ".jsonl" or is_compressed_rollout(path))


def rollout_stem(path: Path) -> str:
    return path.with_suffix("").stem if is_compressed_rollout(path) else path.stem


def rollout_files(root: Path, *, recursive: bool = False) -> Iterator[Path]:
    for path in root.glob("**/rollout-*.jsonl*" if recursive else "rollout-*.jsonl*"):
        if is_rollout_path(path) and path.is_file():
            yield path


def decode_rollout_bytes(path: Path, raw: bytes) -> bytes:
    """Require complete frames, including the last frame of a concatenated log.

    A streaming reader can return a valid JSONL prefix on a truncated frame.
    Such a prefix is useful for inventory only, never for ingest or cleanup.
    """
    if not is_compressed_rollout(path):
        return raw
    out = bytearray()
    decoder = None
    try:
        for offset in range(0, len(raw), 65536):
            pending = raw[offset:offset + 65536]
            while pending:
                if decoder is None:
                    decoder = zstd.ZstdDecompressor().decompressobj()
                out.extend(decoder.decompress(pending))
                pending = decoder.unused_data
                if decoder.eof:
                    decoder = None
    except zstd.ZstdError as exc:
        raise InvalidRolloutCompression("invalid Zstandard rollout") from exc
    if not raw or decoder is not None:
        raise InvalidRolloutCompression("incomplete Zstandard rollout")
    return bytes(out)


def read_rollout_bytes(path: Path, *, limit: int | None = None) -> bytes:
    """Read a bounded metadata prefix or verify and return the complete JSONL."""
    if limit is None:
        return decode_rollout_bytes(path, path.read_bytes())
    if limit < 0:
        raise ValueError("negative rollout prefix size")
    with path.open("rb") as stream:
        if not is_compressed_rollout(path):
            return stream.read(limit)
        try:
            with zstd.ZstdDecompressor().stream_reader(stream, read_across_frames=True) as reader:
                return reader.read(limit)
        except zstd.ZstdError as exc:
            raise InvalidRolloutCompression("invalid Zstandard rollout header") from exc
