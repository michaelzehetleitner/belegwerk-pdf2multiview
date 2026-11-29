"""Mechanical Contract A validation used before and after publication."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from pathlib import Path
from typing import Any

from .words import TOKEN_ENCODING, unpack_tokens
from .writer import STORE_SCHEMA, sha256_file

PUBLIC_TABLES = frozenset(
    {"text", "tokens", "structure", "references", "chunks", "receipt"}
)
RECEIPT_FIELDS = frozenset(
    {
        "source_sha256",
        "route",
        "parsed_pdf_sha256",
        "recipe_version",
        "recipe_config_digest",
        "engine_versions",
        "text_sha256",
        "zotero_library_id",
        "item_key",
        "attachment_key",
        "quality_verdicts",
        "built_at",
    }
)
# Include PubMed Central identifiers alongside other bibliographic identifiers.
REFERENCE_IDENTIFIER_KEYS = frozenset(
    {"doi", "pmid", "pmcid", "arxiv", "issn", "unknown"}
)


def _quality_pages(quality: dict[str, Any]) -> Any:
    """Read current pages or legacy nested page_quality.pages from a receipt."""
    direct = quality.get("pages")
    if isinstance(direct, list):
        return direct
    nested = quality.get("page_quality")
    return nested.get("pages") if isinstance(nested, dict) else None


def _reference_payload(raw: bytes, record_id: str) -> dict[str, Any]:
    try:
        payload = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"reference {record_id} payload is not UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"reference {record_id} payload must be an object")
    return payload


def _validate_references(connection: sqlite3.Connection, text: str) -> None:
    rows = connection.execute(
        "SELECT record_id, kind, text_start, text_end, bibliography_entry_id, "
        'payload FROM "references" ORDER BY ordinal'
    ).fetchall()
    bibliography_ids: set[str] = set()
    citation_links: list[tuple[str, str | None]] = []
    for row in rows:
        record_id = str(row["record_id"])
        start, end = row["text_start"], row["text_end"]
        if start is not None and not 0 <= start <= end <= len(text):
            raise ValueError("reference offset is outside decoded text")
        payload = _reference_payload(row["payload"], record_id)
        if row["kind"] == "bibliography_entry":
            bibliography_ids.add(record_id)
            fields = payload.get("fields")
            if not isinstance(fields, dict):
                raise ValueError(f"bibliography {record_id} requires fields")
            for key in ("authors", "dates", "titles"):
                values = fields.get(key)
                if not isinstance(values, list) or not all(
                    isinstance(value, str) for value in values
                ):
                    raise ValueError(f"bibliography {record_id} has invalid {key}")
            identifiers = fields.get("identifiers")
            if not isinstance(identifiers, dict) or not set(identifiers) <= set(
                REFERENCE_IDENTIFIER_KEYS
            ):
                raise ValueError(f"bibliography {record_id} has invalid identifiers")
            if not all(
                isinstance(values, list)
                and all(isinstance(value, str) for value in values)
                for values in identifiers.values()
            ):
                raise ValueError(f"bibliography {record_id} identifiers must be lists")
            if not isinstance(fields.get("raw_text"), str):
                raise ValueError(f"bibliography {record_id} requires raw_text")
            if payload.get("source") != "grobid-tei":
                raise ValueError(f"bibliography {record_id} requires grobid-tei source")
            if not isinstance(payload.get("tei_id"), str):
                raise ValueError(f"bibliography {record_id} requires tei_id")
            if payload.get("coords") is not None and not isinstance(
                payload["coords"], str
            ):
                raise ValueError(
                    f"bibliography {record_id} coords must be text or null"
                )
        else:
            # An unresolved TEI target may be an empty string or null; both are
            # valid. Check the bibliography_entry_id link separately below.
            if not isinstance(payload.get("text"), str):
                raise ValueError(f"citation {record_id} requires text")
            if payload.get("target") is not None and not isinstance(
                payload["target"], str
            ):
                raise ValueError(f"citation {record_id} target must be text or null")
            citation_links.append((record_id, row["bibliography_entry_id"]))
    for record_id, bibliography_entry_id in citation_links:
        if (
            bibliography_entry_id is not None
            and bibliography_entry_id not in bibliography_ids
        ):
            raise ValueError(
                f"citation {record_id} links to a missing bibliography entry"
            )


def _store_root(paper_dir: Path) -> Path:
    if paper_dir.parent.name == ".staging":
        return paper_dir.parents[2]
    return paper_dir.parents[1]


def validate_paper_dir(
    paper_dir: Path,
    *,
    expected_doc_id: str | None = None,
    database_path: Path | None = None,
) -> dict[str, Any]:
    paper_dir = Path(paper_dir)
    source = paper_dir / "source.pdf"
    database = (
        Path(database_path) if database_path is not None else paper_dir / "paper.sqlite"
    )
    if not source.is_file() or not database.is_file():
        raise ValueError("paper directory requires source.pdf and paper.sqlite")
    store_format = json.loads(
        (_store_root(paper_dir) / "store-format.json").read_text(encoding="utf-8")
    )
    if store_format.get("schema") != STORE_SCHEMA:
        raise ValueError(f"unsupported store schema: {store_format.get('schema')!r}")

    source_digest = sha256_file(source)
    doc_id = f"zot_{source_digest[:16]}"
    if expected_doc_id is not None and doc_id != expected_doc_id:
        raise ValueError(
            f"document id mismatch: expected {expected_doc_id}, got {doc_id}"
        )
    if paper_dir.name != doc_id:
        raise ValueError(f"paper directory must be named {doc_id}")

    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        missing = PUBLIC_TABLES - tables
        if missing:
            raise ValueError(f"missing public tables: {sorted(missing)}")

        text_rows = connection.execute("SELECT utf8 FROM text").fetchall()
        if len(text_rows) != 1:
            raise ValueError("text must contain exactly one row")
        raw_text = bytes(text_rows[0][0])
        text = raw_text.decode("utf-8")
        if not text.strip():
            raise ValueError("first-slice validation requires non-empty text")

        receipt_rows = connection.execute("SELECT * FROM receipt").fetchall()
        if len(receipt_rows) != 1:
            raise ValueError("receipt must contain exactly one row")
        receipt = dict(receipt_rows[0])
        if RECEIPT_FIELDS - receipt.keys():
            raise ValueError("receipt is missing Contract D fields")
        # Contract A §A.3: optional columns;
        # older stores lack them, and readers take a missing column as NULL.
        for column in ("source_name", "source_folder", "source_root"):
            if not isinstance(receipt.get(column), str | None):
                raise ValueError(f"receipt {column} must be text or null")
        if (receipt.get("source_folder") or "").startswith("/"):
            raise ValueError("receipt source_folder must be relative to its root")
        if not Path(receipt.get("source_root") or "/").is_absolute():
            raise ValueError("receipt source_root must be an absolute path")
        if receipt["source_sha256"] != source_digest:
            raise ValueError("receipt source_sha256 does not match source.pdf")
        if receipt["text_sha256"] != hashlib.sha256(raw_text).hexdigest():
            raise ValueError("receipt text_sha256 does not match text")
        if receipt["route"] not in {"native", "ocr"}:
            raise ValueError("receipt route is invalid")
        # Repaired PDFs are optional for legacy and native-route papers.
        # When present their digest must equal the receipt's parsed PDF digest.
        repaired = paper_dir / "repaired.pdf"
        has_repaired = repaired.is_file()
        if has_repaired and sha256_file(repaired) != receipt["parsed_pdf_sha256"]:
            raise ValueError("repaired.pdf does not match receipt parsed_pdf_sha256")
        if (
            receipt["route"] == "native"
            and receipt["parsed_pdf_sha256"] != source_digest
        ):
            raise ValueError("native route parsed hash must equal source hash")
        json.loads(receipt["engine_versions"])
        quality = json.loads(receipt["quality_verdicts"])
        pages = _quality_pages(quality)
        if not isinstance(pages, list):
            raise ValueError(
                "quality_verdicts must carry a page list at "
                "'pages' or 'page_quality.pages'"
            )

        frames = connection.execute(
            "SELECT page_index, source_media_box, parsed_media_box "
            "FROM structure WHERE kind='page_frame' ORDER BY page_index"
        ).fetchall()
        if [row["page_index"] for row in frames] != list(range(len(frames))):
            raise ValueError("page frames must be unique and contiguous from zero")
        if not frames or any(
            row["source_media_box"] is None or row["parsed_media_box"] is None
            for row in frames
        ):
            raise ValueError("every page requires source and parsed media boxes")
        if len(pages) != len(frames):
            raise ValueError("quality page decisions must equal the page-frame count")

        role_rows = connection.execute(
            "SELECT text_start, text_end, payload FROM structure "
            "WHERE kind='role' AND source='docling' AND text_start IS NOT NULL"
        ).fetchall()
        if not role_rows:
            raise ValueError("at least one offset-bearing docling role row is required")
        for row in role_rows:
            start, end = row["text_start"], row["text_end"]
            if not 0 <= start <= end <= len(text):
                raise ValueError("docling role offset is outside decoded text")
            payload = json.loads(bytes(row["payload"]).decode("utf-8"))
            provenance = payload.get("item", {}).get("prov")
            if not isinstance(provenance, list) or not provenance:
                raise ValueError("offset-bearing docling role requires item.prov")
            for fragment in provenance:
                if int(fragment.get("page_no", 0)) < 1 or not isinstance(
                    fragment.get("bbox"), dict
                ):
                    raise ValueError("docling provenance requires page_no and bbox")

        for row in connection.execute(
            "SELECT text_start, text_end FROM structure WHERE text_start IS NOT NULL"
        ):
            if not 0 <= row[0] <= row[1] <= len(text):
                raise ValueError("structure offset is outside decoded text")
        _validate_references(connection, text)

        token_rows = connection.execute(
            "SELECT encoding, token_count, packed FROM tokens"
        ).fetchall()
        if len(token_rows) != 1 or token_rows[0]["encoding"] != TOKEN_ENCODING:
            raise ValueError("tokens requires the Contract A encoding")
        tokens = unpack_tokens(bytes(token_rows[0]["packed"]))
        if len(tokens) != token_rows[0]["token_count"]:
            raise ValueError("tokens count disagrees with packed payload")
        for token in tokens:
            if token.page_index >= len(frames):
                raise ValueError("token page is outside the page-frame universe")
            if token.text_offset + token.text_length > len(text):
                raise ValueError("token text range is outside decoded text")
            if not text[token.text_offset : token.text_offset + token.text_length]:
                raise ValueError("token range must select text")
            if not all(math.isfinite(value) for value in token.bbox):
                raise ValueError("token rectangle must be finite")
        return {
            "schema": store_format["schema"],
            "doc_id": doc_id,
            "page_count": len(frames),
            "text_code_points": len(text),
            "token_count": len(tokens),
            "docling_roles_with_offsets": len(role_rows),
            "route": receipt["route"],
            "repaired_pdf_retained": has_repaired,
        }
    finally:
        connection.close()
