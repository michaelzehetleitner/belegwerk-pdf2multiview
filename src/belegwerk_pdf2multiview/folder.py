"""Intake PDFs under a root and retain where each file came from.

Receipts retain each input's name, relative folder and intake root. These provide
metadata when no Zotero library is used. Keep names in Unicode NFC and compare
changed or missing files only with earlier intakes from the same resolved root."""

from __future__ import annotations

import os
import sqlite3
import unicodedata
from collections.abc import Iterable
from pathlib import Path


class FolderError(ValueError):
    """A folder intake that cannot start; the CLI prints it and exits with 2."""

    exit_code = 2


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", value)


def source_location(pdf: Path, root: Path | None) -> tuple[str, str | None]:
    """The receipt's `(source_name, source_folder)` for `pdf` ingested under `root`.

    `source_folder` is `/`-separated and relative to `root`, `""` for the root itself,
    and None when no root was given (a manifest or a single file).
    """
    name = _nfc(Path(pdf).name)
    if root is None:
        return name, None
    candidates = (
        (Path(os.path.abspath(pdf)).parent, Path(os.path.abspath(root))),
        (Path(pdf).resolve().parent, Path(root).resolve()),
    )
    for folder, base in candidates:
        try:
            relative = folder.relative_to(base)
        except ValueError:
            continue
        return name, _nfc("/".join(relative.parts))
    raise ValueError(f"{pdf} is not inside the intake root {root}")


def intake_root(root: Path | None) -> str | None:
    """The receipt's `source_root`: the intake root's absolute, resolved path."""
    return None if root is None else str(Path(root).resolve())


def intake_path(pdf: Path, root: Path) -> str:
    """`pdf`'s path relative to the intake root, as `source_folder/source_name`."""
    name, folder = source_location(pdf, root)
    return f"{folder}/{name}" if folder else name


def _read_receipt(paper_dir: Path) -> dict[str, object]:
    database = Path(paper_dir) / "paper.sqlite"
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute("SELECT * FROM receipt").fetchone()
    finally:
        connection.close()
    return dict(row) if row is not None else {}


def read_source_location(
    paper_dir: Path,
) -> tuple[str | None, str | None, str | None]:
    """A receipt's source name, folder and root; a missing column reads as NULL."""
    receipt = _read_receipt(paper_dir)
    values = (receipt.get(f"source_{key}") for key in ("name", "folder", "root"))
    name, folder, root = (value if isinstance(value, str) else None for value in values)
    return name, folder, root


def read_folder_intakes(store: Path, root: Path) -> dict[str, tuple[str, str]]:
    """Relative path → `(built_at, doc_id)` of the latest intake of `root` there.

    Only papers whose `source_root` is `root` count: other roots, and papers that took
    no part in a folder intake (manifest, single file, older stores), are left out.
    """
    documents = Path(store) / "documents"
    wanted = _nfc(str(Path(root).resolve()))
    latest: dict[str, tuple[str, str]] = {}
    if not documents.is_dir():
        return latest
    for paper in sorted(documents.iterdir()):
        if not paper.name.startswith("zot_") or not (paper / "paper.sqlite").is_file():
            continue
        receipt = _read_receipt(paper)
        name, folder = receipt.get("source_name"), receipt.get("source_folder")
        paper_root = receipt.get("source_root")
        if not isinstance(name, str) or not isinstance(folder, str):
            continue
        if not isinstance(paper_root, str) or _nfc(paper_root) != wanted:
            continue
        path = f"{folder}/{name}" if folder else name
        entry = (str(receipt.get("built_at") or ""), paper.name)
        latest[path] = max(latest.get(path, entry), entry)
    return latest


def intake_changes(
    previous: dict[str, tuple[str, str]],
    present: Iterable[str],
    ingested: Iterable[tuple[str, str]],
) -> dict[str, list[dict[str, str]]]:
    """Files changed since their last intake, and files gone from the folder.

    `previous` is `read_folder_intakes` taken before this run; `present` is every
    relative path in the folder now (before `--limit`); `ingested` pairs each path this
    run took with its document id. Old documents are kept; nothing is deleted.
    """
    present = set(present)
    changed = [
        {"path": path, "old_doc_id": previous[path][1], "new_doc_id": doc_id}
        for path, doc_id in sorted(ingested)
        if path in previous and previous[path][1] != doc_id
    ]
    missing = [
        {"path": path, "old_doc_id": doc_id}
        for path, (_built_at, doc_id) in sorted(previous.items())
        if path not in present
    ]
    return {"changed_since_intake": changed, "missing_from_folder": missing}


def find_folder_pdfs(root: Path) -> tuple[Path, ...]:
    """Every `*.pdf` under `root` (any case), in relative-path order.

    Hidden files and folders are skipped, and so is any Contract A store inside the
    root: its `source.pdf` and `repaired.pdf` files are copies, not new documents.
    """
    root = Path(root)
    if not root.is_dir():
        raise FolderError(f"bw-ingest folder: {root} is not a folder")
    found: list[tuple[tuple[str, ...], Path]] = []
    for raw_folder, folders, files in os.walk(root):
        if "store-format.json" in files:
            folders[:] = []
            continue
        folders[:] = [name for name in folders if not name.startswith(".")]
        for name in files:
            if name.startswith(".") or not name.lower().endswith(".pdf"):
                continue
            path = Path(raw_folder) / name
            if path.is_file():
                key = tuple(_nfc(part) for part in path.relative_to(root).parts)
                found.append((key, path))
    found.sort(key=lambda entry: entry[0])
    return tuple(path for _key, path in found)
