"""Contract A SQLite layout and kill-safe paper-directory publication."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .assemble import AssemblyResult
from .words import TOKEN_ENCODING, pack_rect, pack_tokens

STORE_SCHEMA = "belegwerk/lean-paper-store.v1"
RECIPE_VERSION = "ingest-v1"
_APPLICATION_ID = 0x42574431

_SCHEMA = """
CREATE TABLE text (utf8 BLOB NOT NULL);
CREATE TRIGGER text_exactly_one
BEFORE INSERT ON text WHEN (SELECT count(*) FROM text) >= 1
BEGIN SELECT RAISE(ABORT, 'text accepts exactly one row'); END;

CREATE TABLE tokens (
    encoding TEXT NOT NULL,
    token_count INTEGER NOT NULL CHECK (token_count >= 0),
    packed BLOB NOT NULL
);
CREATE TRIGGER tokens_exactly_one
BEFORE INSERT ON tokens WHEN (SELECT count(*) FROM tokens) >= 1
BEGIN SELECT RAISE(ABORT, 'tokens accepts exactly one row'); END;

CREATE TABLE structure (
    ordinal INTEGER PRIMARY KEY CHECK (ordinal >= 0),
    record_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    text_start INTEGER,
    text_end INTEGER,
    parent_id TEXT,
    role TEXT,
    source TEXT,
    payload BLOB NOT NULL,
    page_index INTEGER,
    source_rotate INTEGER,
    source_media_box BLOB,
    source_crop_box BLOB,
    parsed_rotate INTEGER,
    parsed_media_box BLOB,
    parsed_crop_box BLOB,
    CHECK ((text_start IS NULL) = (text_end IS NULL)),
    CHECK (text_start IS NULL OR (text_start >= 0 AND text_end >= text_start)),
    CHECK (kind IN ('heading', 'section', 'role', 'table_serialisation',
                    'figure', 'caption', 'furniture_role', 'page_frame', 'page_text')),
    CHECK ((kind IN ('page_frame', 'page_text')) = (page_index IS NOT NULL)),
    CHECK (page_index IS NULL OR page_index >= 0)
);

CREATE TABLE "references" (
    ordinal INTEGER PRIMARY KEY CHECK (ordinal >= 0),
    record_id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL CHECK (kind IN ('bibliography_entry', 'citation_marker')),
    text_start INTEGER,
    text_end INTEGER,
    bibliography_entry_id TEXT,
    payload BLOB NOT NULL,
    CHECK ((text_start IS NULL) = (text_end IS NULL)),
    CHECK (text_start IS NULL OR (text_start >= 0 AND text_end >= text_start)),
    CHECK (kind = 'citation_marker' OR bibliography_entry_id IS NULL)
);

CREATE TABLE chunks (
    chunk_id TEXT PRIMARY KEY,
    ordinal INTEGER NOT NULL UNIQUE CHECK (ordinal >= 0),
    text_start INTEGER NOT NULL CHECK (text_start >= 0),
    text_end INTEGER NOT NULL CHECK (text_end >= text_start),
    text_ranges BLOB NOT NULL,
    payload BLOB NOT NULL
);

CREATE TABLE receipt (
    source_sha256 TEXT NOT NULL,
    route TEXT NOT NULL CHECK (route IN ('native', 'ocr')),
    parsed_pdf_sha256 TEXT NOT NULL,
    recipe_version TEXT NOT NULL,
    recipe_config_digest TEXT NOT NULL,
    engine_versions TEXT NOT NULL CHECK (json_valid(engine_versions)),
    text_sha256 TEXT NOT NULL,
    zotero_library_id TEXT,
    item_key TEXT,
    attachment_key TEXT,
    quality_verdicts TEXT NOT NULL CHECK (json_valid(quality_verdicts)),
    built_at TEXT NOT NULL,
    source_name TEXT,
    source_folder TEXT,
    source_root TEXT,
    CHECK (route != 'native' OR parsed_pdf_sha256 = source_sha256)
);
CREATE TRIGGER receipt_exactly_one
BEFORE INSERT ON receipt WHEN (SELECT count(*) FROM receipt) >= 1
BEGIN SELECT RAISE(ABORT, 'receipt accepts exactly one row'); END;
"""


@dataclass(frozen=True)
class WriteResult:
    paper_dir: Path
    skipped: bool


class StoreBusyError(RuntimeError):
    """A live process owns the store writer lock."""

    exit_code = 3

    def __init__(self, pid: int, started_at: str) -> None:
        super().__init__(f"store busy: pid {pid} since {started_at}")


class StaleStoreLockError(RuntimeError):
    """A lock is present but its recorded process is no longer alive."""

    exit_code = 4

    def __init__(self, path: Path) -> None:
        super().__init__(f"stale lock: remove {path} after checking")


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class StoreWriterLock:
    """An exclusive, operator-cleared store writer lock.

    The lock is deliberately a plain file rather than an advisory lock so it
    survives an unclean process exit and makes the operator's next action
    explicit.  SIGTERM is handled here for single-paper runs; batch installs
    its own draining handler and releases this context once draining ends.
    """

    def __init__(self, store: Path, *, command: str | None = None) -> None:
        self.store = Path(store).resolve()
        self.path = self.store / ".writer.lock"
        self.command = command or " ".join(sys.argv)
        self._identity: tuple[int, int] | None = None
        self._previous_sigterm: Any = None
        self._signal_handler: Any = None

    def __enter__(self) -> StoreWriterLock:
        self.store.mkdir(parents=True, exist_ok=True)
        started_at = datetime.now(UTC).isoformat()
        try:
            descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                pid = value.get("pid")
                started = value.get("started_at")
            except (OSError, json.JSONDecodeError):
                raise StaleStoreLockError(self.path) from exc
            if isinstance(pid, int) and isinstance(started, str) and _pid_is_alive(pid):
                raise StoreBusyError(pid, started) from exc
            raise StaleStoreLockError(self.path) from exc
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(
                    canonical_json(
                        {
                            "pid": os.getpid(),
                            "started_at": started_at,
                            "command": self.command,
                        }
                    )
                    + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
            stat = self.path.stat()
            self._identity = (stat.st_dev, stat.st_ino)
        except Exception:
            self.path.unlink(missing_ok=True)
            raise
        if threading.current_thread() is threading.main_thread():
            self._previous_sigterm = signal.getsignal(signal.SIGTERM)

            def release_on_sigterm(signum: int, frame: Any) -> None:
                self.release()
                if self._previous_sigterm is signal.SIG_IGN:
                    return
                if self._previous_sigterm is signal.SIG_DFL:
                    signal.signal(signal.SIGTERM, signal.SIG_DFL)
                    os.kill(os.getpid(), signum)
                    return
                self._previous_sigterm(signum, frame)

            self._signal_handler = release_on_sigterm
            signal.signal(signal.SIGTERM, release_on_sigterm)
        return self

    def release(self) -> None:
        if self._identity is None:
            return
        try:
            stat = self.path.stat()
        except FileNotFoundError:
            pass
        else:
            if (stat.st_dev, stat.st_ino) == self._identity:
                self.path.unlink()
        self._identity = None

    def __exit__(self, *_args: Any) -> None:
        if (
            self._signal_handler is not None
            and signal.getsignal(signal.SIGTERM) is self._signal_handler
        ):
            signal.signal(signal.SIGTERM, self._previous_sigterm)
        self.release()


def store_writer_lock(store: Path, *, command: str | None = None) -> StoreWriterLock:
    """Take the Contract A one-writer lock for ``store``."""

    return StoreWriterLock(store, command=command)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def document_id(source_pdf: Path) -> str:
    return f"zot_{sha256_file(source_pdf)[:16]}"


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def recipe_config_digest(config: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(config).encode("utf-8")).hexdigest()


def ensure_store(
    store: Path,
    *,
    store_instance_id: str | None = None,
    lock_held: bool = False,
) -> None:
    if not lock_held:
        with store_writer_lock(store):
            ensure_store(store, store_instance_id=store_instance_id, lock_held=True)
        return
    store.mkdir(parents=True, exist_ok=True)
    (store / "documents" / ".staging").mkdir(parents=True, exist_ok=True)
    format_path = store / "store-format.json"
    if format_path.exists():
        value = json.loads(format_path.read_text(encoding="utf-8"))
        if value.get("schema") != STORE_SCHEMA or value.get("documents") != "documents":
            raise ValueError("store-format.json does not satisfy Contract A")
        return
    value = {
        "schema": STORE_SCHEMA,
        "documents": "documents",
        "store_instance_id": store_instance_id or store.name,
    }
    descriptor, raw_temp = tempfile.mkstemp(prefix=".store-format.", dir=store)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(canonical_json(value) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(raw_temp, format_path)
    finally:
        with suppress(FileNotFoundError):
            Path(raw_temp).unlink()


def _build_sqlite(
    path: Path,
    assembly: AssemblyResult,
    *,
    source_sha256: str,
    parsed_pdf_sha256: str,
    route: str,
    config_digest: str,
    engine_versions: dict[str, Any],
    quality_verdicts: dict[str, Any],
    zotero_library_id: str | None,
    item_key: str | None,
    attachment_key: str | None,
    source_name: str | None = None,
    source_folder: str | None = None,
    source_root: str | None = None,
) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        connection.executescript(_SCHEMA)
        connection.execute(f"PRAGMA application_id={_APPLICATION_ID}")
        connection.execute("PRAGMA user_version=1")
        text_bytes = assembly.text.encode("utf-8")
        connection.execute("INSERT INTO text(utf8) VALUES (?)", (text_bytes,))
        connection.execute(
            "INSERT INTO tokens(encoding, token_count, packed) VALUES (?, ?, ?)",
            (TOKEN_ENCODING, len(assembly.tokens), pack_tokens(assembly.tokens)),
        )
        for ordinal, row in enumerate(assembly.structure):
            connection.execute(
                "INSERT INTO structure(ordinal, record_id, kind, text_start, text_end, "
                "parent_id, role, source, payload, page_index, source_rotate, "
                "source_media_box, source_crop_box, parsed_rotate, parsed_media_box, "
                "parsed_crop_box) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    ordinal,
                    row.record_id,
                    row.kind,
                    row.text_start,
                    row.text_end,
                    row.parent_id,
                    row.role,
                    row.source,
                    row.payload,
                    row.page_index,
                    row.source_rotate,
                    pack_rect(row.source_media_box),
                    pack_rect(row.source_crop_box),
                    row.parsed_rotate,
                    pack_rect(row.parsed_media_box),
                    pack_rect(row.parsed_crop_box),
                ),
            )
        connection.execute(
            "INSERT INTO receipt(source_sha256, route, parsed_pdf_sha256, "
            "recipe_version, "
            "recipe_config_digest, engine_versions, text_sha256, zotero_library_id, "
            "item_key, attachment_key, quality_verdicts, built_at, source_name, "
            "source_folder, source_root) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source_sha256,
                route,
                parsed_pdf_sha256,
                RECIPE_VERSION,
                config_digest,
                canonical_json(engine_versions),
                hashlib.sha256(text_bytes).hexdigest(),
                zotero_library_id,
                item_key,
                attachment_key,
                canonical_json(quality_verdicts),
                datetime.now(UTC).isoformat(),
                source_name,
                source_folder,
                source_root,
            ),
        )
        connection.commit()
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity check failed: {integrity}")
    finally:
        connection.close()
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _write_docling_sidecar(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as handle:
        handle.write(canonical_json(document))


def _append_grobid_input(store: Path, paper_dir: Path) -> None:
    target = store / "grobid-input.txt"
    entries: dict[str, str] = {}
    if target.exists():
        for line in target.read_text(encoding="utf-8").splitlines():
            if not line or line == "doc_id\tsource_pdf":
                continue
            if "\t" in line:
                doc_id, source_pdf = line.split("\t", 1)
            else:
                source_pdf = line
                doc_id = Path(source_pdf).parent.name
            if doc_id.startswith("zot_"):
                entries[doc_id] = source_pdf
    entries[paper_dir.name] = str(paper_dir / "source.pdf")
    descriptor, raw_temp = tempfile.mkstemp(prefix=".grobid-input.", dir=store)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("doc_id\tsource_pdf\n")
            for doc_id, source_pdf in sorted(entries.items()):
                handle.write(f"{doc_id}\t{source_pdf}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(raw_temp, target)
    finally:
        with suppress(FileNotFoundError):
            Path(raw_temp).unlink()


def write_grobid_input(store: Path, *, lock_held: bool = False) -> Path:
    """Rebuild the operator TSV from complete published paper directories."""

    if not lock_held:
        with store_writer_lock(store):
            return write_grobid_input(store, lock_held=True)

    documents = store / "documents"
    target = store / "grobid-input.txt"
    rows = [
        (paper.name, str(paper / "source.pdf"))
        for paper in sorted(documents.iterdir())
        if paper.name.startswith("zot_") and (paper / "source.pdf").is_file()
    ]
    descriptor, raw_temp = tempfile.mkstemp(prefix=".grobid-input.", dir=store)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("doc_id\tsource_pdf\n")
            for doc_id, source_pdf in rows:
                handle.write(f"{doc_id}\t{source_pdf}\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(raw_temp, target)
    finally:
        with suppress(FileNotFoundError):
            Path(raw_temp).unlink()
    return target


def publish_paper(
    store: Path,
    source_pdf: Path,
    parsed_pdf: Path,
    assembly: AssemblyResult,
    *,
    route: str,
    recipe_config: dict[str, Any],
    engine_versions: dict[str, Any],
    quality_verdicts: dict[str, Any],
    docling_document: dict[str, Any] | None,
    zotero_library_id: str | None = None,
    item_key: str | None = None,
    attachment_key: str | None = None,
    source_name: str | None = None,
    source_folder: str | None = None,
    source_root: str | None = None,
    replace: bool = False,
    update_grobid_input: bool = True,
    fault_hook: Callable[[str], None] | None = None,
    lock_held: bool = False,
) -> WriteResult:
    """Validate in ``.staging`` and atomically rename a whole paper directory."""

    lock = nullcontext() if lock_held else store_writer_lock(store)
    with lock:
        return _publish_paper(
            store,
            source_pdf,
            parsed_pdf,
            assembly,
            route=route,
            recipe_config=recipe_config,
            engine_versions=engine_versions,
            quality_verdicts=quality_verdicts,
            docling_document=docling_document,
            zotero_library_id=zotero_library_id,
            item_key=item_key,
            attachment_key=attachment_key,
            source_name=source_name,
            source_folder=source_folder,
            source_root=source_root,
            replace=replace,
            update_grobid_input=update_grobid_input,
            fault_hook=fault_hook,
        )


def _publish_paper(
    store: Path,
    source_pdf: Path,
    parsed_pdf: Path,
    assembly: AssemblyResult,
    *,
    route: str,
    recipe_config: dict[str, Any],
    engine_versions: dict[str, Any],
    quality_verdicts: dict[str, Any],
    docling_document: dict[str, Any] | None,
    zotero_library_id: str | None = None,
    item_key: str | None = None,
    attachment_key: str | None = None,
    source_name: str | None = None,
    source_folder: str | None = None,
    source_root: str | None = None,
    replace: bool = False,
    update_grobid_input: bool = True,
    fault_hook: Callable[[str], None] | None = None,
) -> WriteResult:
    """Publish while the caller holds the Contract A writer lock."""

    ensure_store(store, lock_held=True)
    doc_id = document_id(source_pdf)
    documents = store / "documents"
    target = documents / doc_id
    if target.exists() and not replace:
        return WriteResult(target, True)
    staging = documents / ".staging" / doc_id
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    try:
        shutil.copy2(source_pdf, staging / "source.pdf")
        source_digest = sha256_file(source_pdf)
        parsed_digest = sha256_file(parsed_pdf)
        if route == "ocr":
            # Repaired-PDF transport: the OCR route's
            # working PDF is retained beside the paper it belongs to. It is as
            # irreplaceable as source.pdf — ocrmypdf is not byte-reproducible, so it
            # cannot be rebuilt — and it is what GROBID must be sent, because source.pdf
            # is the file the router already rejected. Copied into .staging so the
            # atomic rename publishes it with the paper. The native route retains
            # nothing new: there its parsed PDF is a copy of the source.
            shutil.copy2(parsed_pdf, staging / "repaired.pdf")
        _build_sqlite(
            staging / "paper.sqlite",
            assembly,
            source_sha256=source_digest,
            parsed_pdf_sha256=parsed_digest,
            route=route,
            config_digest=recipe_config_digest(recipe_config),
            engine_versions=engine_versions,
            quality_verdicts=quality_verdicts,
            zotero_library_id=zotero_library_id,
            item_key=item_key,
            attachment_key=attachment_key,
            source_name=source_name,
            source_folder=source_folder,
            source_root=source_root,
        )
        if docling_document is not None:
            _write_docling_sidecar(
                staging / "observations" / "docling.json.gz", docling_document
            )
        from .validate import validate_paper_dir

        validate_paper_dir(staging, expected_doc_id=doc_id)
        if fault_hook is not None:
            fault_hook("before_publish")
        backup = documents / ".staging" / f"{doc_id}.previous"
        if backup.exists():
            shutil.rmtree(backup)
        if target.exists():
            os.replace(target, backup)
        try:
            os.replace(staging, target)
        except Exception:
            if backup.exists() and not target.exists():
                os.replace(backup, target)
            raise
        if backup.exists():
            shutil.rmtree(backup)
        if update_grobid_input:
            _append_grobid_input(store, target)
        return WriteResult(target, False)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
