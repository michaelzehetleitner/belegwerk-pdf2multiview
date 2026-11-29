from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import sqlite3
import stat
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .coords_repair import has_damaged_coords
from .grobid_transport import (
    ARCHIVE_SANDWICH,
    REPAIRED,
    SOURCE,
    Transport,
    choose_transport,
    transport_matching,
)
from .profile import LrzGrobid

SCHEMA_VERSION = "grobid_parse_perspective.v1"
CONTRACT_VERSION = "grobid_parse_perspective_contract.v1"
CONFIG_ID = "grobid-0.9.0-crf-full"
FLAGS = (
    "-r",
    "-teiCoordinates",
    "-segmentSentences",
    "-addElementId",
    "-includeRawCitations",
    "-ignoreAssets",
    "-exe",
    "processFullText",
)
# The LRZ account, host, remote folders and Slurm site values are the person's
# (CONTRACT-F `[grobid.lrz]`) and arrive as an `LrzGrobid`; nothing here names them.
_BATCH_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DOC_ID = re.compile(r"^zot_[0-9a-f]{16}$")

# Resolve the TEI pool and batches from the store's library root (Contract A).
POOL_DIRECTORY = Path("var/grobid/pool")
BATCH_DIRECTORY = Path("var/grobid/batches")

# Remote runtime limits are separate from the extraction recipe. Large scanned
# documents may need more time and memory than GROBID defaults allow.
PDFALTO_TIMEOUT_SECONDS = 300
PDFALTO_MEMORY_LIMIT_MB = 8_192
PDF_BLOCKS_MAX = 500_000
PDF_TOKENS_MAX = 5_000_000
# pdfalto is a separate native process inside the same Slurm allocation, so its limit
# and the JVM heap have to fit under --mem together: 8,192 + 6,144 < 16,384.
SLURM_MEMORY = "16G"
JAVA_HEAP = "6G"
# A shard of ~42 documents at the old two hours left no room for a 300-second pdfalto.
SLURM_TIME = "04:00:00"


def library_root(store: Path) -> Path:
    """The library root holding a Contract A store: <library>/var/stores/<name>."""
    return Path(store).resolve().parents[2]


def pool_for(store: Path) -> Path:
    """The TEI pool serving a store."""
    return library_root(store) / POOL_DIRECTORY


def batches_for(store: Path) -> Path:
    """The LRZ transport batch root serving a store."""
    return library_root(store) / BATCH_DIRECTORY


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class StageResult:
    batch_dir: Path
    input_count: int
    skipped_existing: int
    elapsed_seconds: float
    # How each staged paper's PDF was chosen, per tier (see grobid_transport).
    sent_from: dict[str, int] = field(default_factory=dict)
    # OCR-route papers given the very file the router rejected, because neither a
    # retained `repaired.pdf` nor an archived sandwich exists for them.
    ocr_route_sent_from_source: int = 0
    # OCR-route papers that HAVE an archived sandwich which was not used, because
    # `source.pdf` carries text of its own and the archive holds only a whole-document
    # forced OCR. A page-scoped re-ingestion is the fix for these, not the archive.
    archive_declined_source_has_text: int = 0
    # --redo-malformed-coords only: papers whose malformed TEI cannot be replaced,
    # because the file that produced it is no longer anywhere on this machine.
    # Nothing repairs these but a fresh ingestion.
    unrepairable_source_gone: int = 0


@dataclass(frozen=True)
class StagedPdf:
    parsed_sha256: str
    source_sha256: str
    path: Path
    expected_tei_name: str


@dataclass(frozen=True)
class CheckResult:
    batch_dir: Path
    batch_id: str
    input_manifest_sha256: str
    input_count: int
    remote: str
    remote_batch_dir: str
    staged_pdfs: tuple[StagedPdf, ...]
    elapsed_seconds: float


def _read_doc_ids(path: Path) -> list[str]:
    values = (raw.strip() for raw in path.read_text(encoding="utf-8").splitlines())
    rows = [
        value.split("\t", 1)[0]
        for value in values
        if value and value != "doc_id" and not value.startswith("doc_id\t")
    ]
    if len(rows) != len(set(rows)):
        raise ValueError("document identifier file contains duplicates")
    return rows


def _paper_digests(paper: Path) -> tuple[str, str, str]:
    """Return the paper's source digest, parsed digest and ingestion route.

    Consult both digests when looking up pooled TEI, because OCR can make the working
    PDF differ from the source sent by a previous transport."""
    pdf = paper / "source.pdf"
    database = paper / "paper.sqlite"
    if not pdf.is_file() or not database.is_file():
        raise ValueError(f"paper is incomplete: {paper}")
    source_digest = sha256_file(pdf)
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute("SELECT * FROM receipt").fetchone()
    finally:
        connection.close()
    if row is None or row["source_sha256"] != source_digest:
        raise ValueError(f"receipt does not match source.pdf: {paper.name}")
    parsed_digest = str(row["parsed_pdf_sha256"] or source_digest)
    columns = set(row.keys())
    route = str(row["route"]) if "route" in columns and row["route"] else ""
    if route not in {"native", "ocr"}:
        route = "ocr" if parsed_digest != source_digest else "native"
    return source_digest, parsed_digest, route


def _has_tei(pools: tuple[Path, ...], digests: tuple[str, ...]) -> bool:
    return any(
        (pool / digest / CONFIG_ID / "document.tei.xml").is_file()
        for pool in pools
        for digest in digests
    )


def _malformed_coords_digest(
    pools: tuple[Path, ...], digests: tuple[str, ...]
) -> str | None:
    """Return the pool key for this paper's malformed TEI, if present.

    A paper can already have pooled TEI whose coordinates cannot be projected. Select
    that defect explicitly rather than relying on the all-missing selector."""
    for pool in pools:
        for digest in digests:
            tei = pool / digest / CONFIG_ID / "document.tei.xml"
            if tei.is_file() and has_damaged_coords(tei.read_bytes()):
                return digest
    return None


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def stage_batch(
    store: Path,
    *,
    batch_id: str,
    doc_ids_file: Path | None = None,
    all_missing: bool = False,
    redo_malformed_coords: bool = False,
    transport_root: Path | None = None,
    grobid_pools: tuple[Path, ...] | None = None,
    sandwich_archive: Path | None = None,
    lrz: LrzGrobid,
) -> StageResult:
    """Stage a network-free, manifest-locked batch from a Contract A store.

    `sandwich_archive` None means the library has no archive tier; the command line
    requires the path from a flag or the profile and passes it here.
    """
    started = time.perf_counter()
    if transport_root is None:
        transport_root = batches_for(store)
    # An absent archive is not an error: it is the ordinary state of a library whose
    # papers all carry their own `repaired.pdf`. The tier is skipped silently.
    archive = (
        sandwich_archive.resolve()
        if sandwich_archive is not None and sandwich_archive.is_dir()
        else None
    )
    if grobid_pools is None:
        # An unreadable pool must not be read as "nothing is done yet": staging every
        # paper in the library is exactly the mistake a silent empty pool produces.
        pool = pool_for(store)
        if not pool.is_dir():
            raise FileNotFoundError(
                f"no TEI pool at {pool}; "
                "pass grobid_pools explicitly to stage without one"
            )
        grobid_pools = (pool,)
    chosen = [doc_ids_file is not None, all_missing, redo_malformed_coords]
    if sum(chosen) != 1:
        raise ValueError(
            "choose exactly one of doc_ids_file, all_missing or redo_malformed_coords"
        )
    if not _BATCH_ID.fullmatch(batch_id):
        raise ValueError(f"invalid batch identifier: {batch_id!r}")
    documents = store.resolve() / "documents"
    if doc_ids_file is not None:
        doc_ids = _read_doc_ids(doc_ids_file)
    else:
        doc_ids = sorted(
            path.name
            for path in documents.iterdir()
            if path.is_dir() and path.name.startswith("zot_")
        )
    batch_dir = transport_root.resolve() / batch_id
    if batch_dir.exists():
        raise FileExistsError(batch_dir)
    pools = tuple(path.resolve() for path in grobid_pools)
    selected: list[tuple[Path, str, Transport]] = []
    sent_from = dict.fromkeys((REPAIRED, ARCHIVE_SANDWICH, SOURCE), 0)
    ocr_route_sent_from_source = 0
    archive_declined = 0
    skipped = 0
    unrepairable = 0
    for doc_id in doc_ids:
        if not _DOC_ID.fullmatch(doc_id):
            raise ValueError(f"invalid document identifier: {doc_id!r}")
        paper = documents / doc_id
        source_digest, parsed_digest, route = _paper_digests(paper)
        malformed_under = None
        if redo_malformed_coords:
            # Asked for by the defect, not by absence: a paper qualifies only when the
            # TEI it already has carries coordinates no reader can parse.
            malformed_under = _malformed_coords_digest(
                pools, (source_digest, parsed_digest)
            )
            if malformed_under is None:
                skipped += 1
                continue
        elif _has_tei(pools, (source_digest, parsed_digest)):
            skipped += 1
            continue
        if malformed_under is not None:
            # Re-send the very file that produced the malformed TEI, so the clean one
            # replaces it instead of landing under a different pool key.
            transport = transport_matching(paper, archive, malformed_under)
            if transport is None:
                unrepairable += 1
                continue
        else:
            transport = choose_transport(paper, route, archive)
        # The batch is keyed by the digest of the bytes that actually travel, whichever
        # file that is; `check` re-reads every staged file and enforces exactly that.
        digest = (
            source_digest
            if transport.sent_from == SOURCE
            else sha256_file(transport.path)
        )
        # Consult the actual transport digest as well as both receipt digests: an
        # archived repaired PDF may differ from either receipt while already pooled.
        if (
            not redo_malformed_coords
            and digest != source_digest
            and _has_tei(pools, (digest,))
        ):
            skipped += 1
            continue
        sent_from[transport.sent_from] += 1
        archive_declined += transport.archive_declined
        if route == "ocr" and transport.sent_from == SOURCE:
            ocr_route_sent_from_source += 1
        selected.append((paper, digest, transport))

    input_dir = batch_dir / "input"
    for directory in (input_dir, batch_dir / "output", batch_dir / "logs"):
        directory.mkdir(parents=True)
    shards = min(20, max(1, len(selected)))
    shard_counts = [0] * shards
    for shard in range(shards):
        (input_dir / f"shard-{shard:03d}").mkdir()
    rows = []
    checksum_lines = []
    ordered = sorted(selected, key=lambda value: value[1])
    for input_index, (paper, digest, transport) in enumerate(ordered):
        pdf = transport.path
        shard = input_index % shards
        shard_counts[shard] += 1
        relative_pdf = Path("input") / f"shard-{shard:03d}" / f"{digest}.pdf"
        shutil.copy2(pdf, batch_dir / relative_pdf)
        checksum_lines.append(f"{digest}  {relative_pdf.as_posix()}\n")
        pdf_value = {
            "local_path_at_export": str(pdf.resolve()),
            "basename": pdf.name,
            "sha256": digest,
            "size_bytes": pdf.stat().st_size,
        }
        paper_ref = dict.fromkeys(
            "zotero_item_id citation_key zotero_pdf_attachment_key doi title".split()  # noqa: SIM905
        )
        paper_ref["paper_id"] = paper.name
        rows.append(
            {
                "schema_version": SCHEMA_VERSION,
                "batch_id": batch_id,
                "shard": shard,
                "paper_ref": paper_ref,
                "source_pdf": pdf_value,
                "parsed_pdf": pdf_value,
                "provenance": [{"kind": "contract-a-store", "locator": paper.name}],
                "workspace_ref": None,
                "transport": {
                    "remote_input_name": f"{digest}.pdf",
                    "expected_tei_name": f"{digest}.tei.xml",
                    "sent_from": transport.sent_from,
                    "archive_sandwich_declined": transport.archive_declined,
                },
            }
        )
    input_manifest = batch_dir / "input_manifest.jsonl"
    input_manifest.write_text(
        "".join(
            json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n" for row in rows
        ),
        encoding="utf-8",
    )
    checksums = batch_dir / "input_checksums.sha256"
    checksums.write_text("".join(sorted(checksum_lines)), encoding="ascii")
    remote_batch = f"{lrz.remote_root}/{batch_id}"
    config = {"version": "0.9.0", "engine": "crf", "profile": "full", "flags": list(FLAGS), "container": None, "mem": SLURM_MEMORY, "heap": JAVA_HEAP, "array_concurrency": 20, "runtime_limits": _runtime_limits()}  # noqa: E501  # fmt: skip
    digests = sorted(digest for _, digest, _transport in selected)
    created_at = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")  # noqa: E501  # fmt: skip
    parser = {"name": "grobid", "version": "0.9.0", "entrypoint": "processFullText", "consolidation": "none", "ignore_assets": True}  # noqa: E501  # fmt: skip
    _write_json(
        batch_dir / "batch_manifest.json",
        {
            "schema_version": SCHEMA_VERSION,
            "contract_version": CONTRACT_VERSION,
            "batch_id": batch_id,
            "created_at": created_at,
            "created_by": "belegwerk_pdf2multiview.grobid.stage_batch",
            "remote": {
                "backend": "lrz",
                "host": lrz.host,
                "account": lrz.account,
                "root": remote_batch,
            },
            "parser": parser,
            "grobid_config": config,
            "consulted_pools": [str(pool) for pool in pools],
            "input_manifest_sha256": sha256_file(input_manifest),
            "input_checksums_sha256": sha256_file(checksums),
            "input_count": len(rows),
            "parsed_pdf_sha256": digests,
            "source_pdf_sha256": digests,
            "shards": shards,
            "array_concurrency": 20,
            "shard_input_counts": shard_counts,
        },
    )
    (batch_dir / "grobid_fulltext.slurm").write_text(
        _render_slurm(remote_batch, shards, lrz), encoding="utf-8"
    )
    commands = batch_dir / "remote_commands.sh"
    commands.write_text(
        _render_remote_script(batch_dir, remote_batch, lrz), encoding="utf-8"
    )
    commands.chmod(commands.stat().st_mode | stat.S_IXUSR)
    return StageResult(
        batch_dir,
        len(rows),
        skipped,
        time.perf_counter() - started,
        sent_from=sent_from,
        ocr_route_sent_from_source=ocr_route_sent_from_source,
        archive_declined_source_has_text=archive_declined,
        unrepairable_source_gone=unrepairable,
    )


def check_batch(batch_dir: Path, lrz: LrzGrobid) -> CheckResult:
    """Verify a staged batch and every input byte without contacting LRZ."""
    started = time.perf_counter()
    root = batch_dir.resolve()
    manifest = json.loads((root / "batch_manifest.json").read_text(encoding="utf-8"))
    input_manifest = root / "input_manifest.jsonl"
    if (
        manifest.get("schema_version") != SCHEMA_VERSION
        or manifest.get("contract_version") != CONTRACT_VERSION
    ):
        raise ValueError("unsupported batch manifest contract")
    config = manifest.get("grobid_config", {})
    if (
        config.get("version") != "0.9.0"
        or config.get("engine") != "crf"
        or config.get("profile") != "full"
        or config.get("flags") != list(FLAGS)
    ):
        raise ValueError("GROBID flags are not the ruled full profile")
    expected_remote = {"backend": "lrz", "host": lrz.host, "account": lrz.account, "root": f"{lrz.remote_root}/{root.name}"}  # noqa: E501  # fmt: skip
    if manifest.get("remote") != expected_remote:
        raise ValueError("batch has unexpected LRZ destination")
    if manifest.get("input_manifest_sha256") != sha256_file(input_manifest):
        raise ValueError("input manifest digest mismatch")
    rows = [
        json.loads(line)
        for line in input_manifest.read_text(encoding="utf-8").splitlines()
        if line
    ]
    parsed = []
    sources = set()
    staged_pdfs = []
    shard_counts = [0] * manifest.get("shards", 0)
    for row in rows:
        name = row["transport"]["remote_input_name"]
        parsed_digest = row["parsed_pdf"]["sha256"]
        source_digest = row["source_pdf"]["sha256"]
        shard = row["shard"]
        sharded = root / "input" / f"shard-{shard:03d}" / name
        pdf = sharded if sharded.is_file() else root / "input" / name
        if (
            row.get("schema_version") != SCHEMA_VERSION
            or row.get("batch_id") != root.name
            or not isinstance(shard, int)
            or not 0 <= shard < len(shard_counts)
            or parsed_digest != source_digest
            or name != f"{parsed_digest}.pdf"
            or row["transport"]["expected_tei_name"] != f"{parsed_digest}.tei.xml"
            # A batch staged before repaired-PDF transport existed names no tier; it
            # sent source.pdf for every paper, which is what the absent value means.
            or row["transport"].get("sent_from", SOURCE)
            not in {REPAIRED, ARCHIVE_SANDWICH, SOURCE}
            or sha256_file(pdf) != source_digest
        ):
            raise ValueError(f"staged PDF digest mismatch: {name}")
        if pdf.stat().st_size != row["parsed_pdf"]["size_bytes"]:
            raise ValueError(f"staged PDF size mismatch: {name}")
        parsed.append(parsed_digest)
        sources.add(source_digest)
        shard_counts[shard] += 1
        staged_pdfs.append(
            StagedPdf(
                parsed_digest,
                source_digest,
                pdf,
                row["transport"]["expected_tei_name"],
            )
        )
    if len(parsed) != len(set(parsed)):
        raise ValueError("input manifest contains duplicate parsed PDFs")
    if (
        manifest.get("batch_id") != root.name
        or manifest.get("input_count") != len(rows)
        or manifest.get("parsed_pdf_sha256") != sorted(parsed)
        or manifest.get("source_pdf_sha256") != sorted(sources)
        or manifest.get("shard_input_counts") != shard_counts
    ):
        raise ValueError("batch and input manifests disagree")
    for name in ("grobid_fulltext.slurm", "remote_commands.sh"):
        if not (root / name).is_file():
            raise ValueError(f"missing operator file: {name}")
    slurm = (root / "grobid_fulltext.slurm").read_text(encoding="utf-8")
    commands = (root / "remote_commands.sh").read_text(encoding="utf-8")
    if lrz.grobid_src not in slurm or any(flag not in slurm for flag in FLAGS):
        raise ValueError("Slurm script does not match the GROBID configuration")
    if lrz.endpoint not in commands or expected_remote["root"] not in commands:
        raise ValueError("operator script does not match the LRZ destination")
    checksum_path = root / "input_checksums.sha256"
    checksum_digest = manifest.get("input_checksums_sha256")
    if checksum_digest is not None:
        expected_lines = sorted(
            f"{item.source_sha256}  {item.path.relative_to(root).as_posix()}\n"
            for item in staged_pdfs
        )
        if (
            not checksum_path.is_file()
            or sha256_file(checksum_path) != checksum_digest
            or checksum_path.read_text(encoding="ascii") != "".join(expected_lines)
        ):
            raise ValueError("input checksum artefact mismatch")
        if "#SBATCH --array" not in slurm:
            raise ValueError("new batch does not use a Slurm array")
    endpoint = f"{expected_remote['account']}@{expected_remote['host']}"
    return CheckResult(
        root,
        root.name,
        manifest["input_manifest_sha256"],
        len(rows),
        endpoint,
        expected_remote["root"],
        tuple(staged_pdfs),
        time.perf_counter() - started,
    )


def _runtime_limits() -> dict[str, Any]:
    """The raised pdfalto/GROBID ceilings, as the manifest records them."""
    return {
        "pdfalto_timeout_seconds": PDFALTO_TIMEOUT_SECONDS,
        "pdfalto_memory_limit_mb": PDFALTO_MEMORY_LIMIT_MB,
        "pdf_blocks_max": PDF_BLOCKS_MAX,
        "pdf_tokens_max": PDF_TOKENS_MAX,
        "slurm_time": SLURM_TIME,
    }


def _render_slurm(remote_batch: str, shards: int, lrz: LrzGrobid) -> str:
    flags = " \\\n".join(
        f"  {flag}" for flag in (*FLAGS[:-2], f"{FLAGS[-2]} {FLAGS[-1]}")
    )
    return f"""#!/bin/bash
#SBATCH --job-name=grobid_fulltext
#SBATCH --clusters={lrz.clusters}
#SBATCH --partition={lrz.partition}
#SBATCH --array=0-{shards - 1}%20
#SBATCH --time={SLURM_TIME}
#SBATCH --cpus-per-task=1
#SBATCH --mem={SLURM_MEMORY}
#SBATCH --output={remote_batch}/logs/grobid-%A_%a.out
#SBATCH --error={remote_batch}/logs/grobid-%A_%a.err
set -euo pipefail
module load {lrz.java_module}
GROBID_SRC={lrz.grobid_src}
SHARD=$(printf 'shard-%03d' "$SLURM_ARRAY_TASK_ID")
INPUT_DIR={remote_batch}/input/$SHARD
OUTPUT_DIR={remote_batch}/output/$SHARD
mkdir -p "$OUTPUT_DIR"
cd "$GROBID_SRC"
# Runtime ceilings, not a recipe change: the recipe stays {CONFIG_ID}.
# pdfalto runs beside the JVM in the same allocation, so --mem covers both.
java -Xmx{JAVA_HEAP} \\
  -Dgrobid.pdf.pdfalto.timeoutSec={PDFALTO_TIMEOUT_SECONDS} \\
  -Dgrobid.pdf.pdfalto.memoryLimitMb={PDFALTO_MEMORY_LIMIT_MB} \\
  -Dgrobid.pdf.blocks.max={PDF_BLOCKS_MAX} \\
  -Dgrobid.pdf.tokens.max={PDF_TOKENS_MAX} \\
  -Djava.library.path=grobid-home/lib/lin-64:grobid-home/lib/lin-64/jep \\
  -jar grobid-core/build/libs/grobid-core-0.9.0-onejar.jar \\
  -gH grobid-home \\
  -dIn "$INPUT_DIR" \\
  -dOut "$OUTPUT_DIR" \\
{flags}
"""


def _render_remote_script(batch_dir: Path, remote_batch: str, lrz: LrzGrobid) -> str:
    local = shlex.quote(str(batch_dir.resolve()))
    return f"""#!/bin/bash
set -euo pipefail
REMOTE={lrz.endpoint}
REMOTE_BATCH_DIR={remote_batch}
LOCAL_BATCH_DIR={local}
case "${{1:-}}" in
  upload)
    ssh "$REMOTE" \\
      "mkdir -p '$REMOTE_BATCH_DIR/input' '$REMOTE_BATCH_DIR/output' \\
      '$REMOTE_BATCH_DIR/logs'"
    rsync -av --progress \\
      "$LOCAL_BATCH_DIR/input/" \\
      "${{REMOTE}}:${{REMOTE_BATCH_DIR}}/input/"
    rsync -av --progress \\
      "$LOCAL_BATCH_DIR/batch_manifest.json" \\
      "$LOCAL_BATCH_DIR/input_manifest.jsonl" \\
      "$LOCAL_BATCH_DIR/input_checksums.sha256" \\
      "$LOCAL_BATCH_DIR/grobid_fulltext.slurm" \\
      "${{REMOTE}}:${{REMOTE_BATCH_DIR}}/"
    ssh "$REMOTE" "cd '$REMOTE_BATCH_DIR' && sbatch grobid_fulltext.slurm" ;;
  monitor) ssh "$REMOTE" "squeue --clusters={lrz.clusters} -u \\$USER" ;;
  fetch)
    rsync -av --progress \\
      "${{REMOTE}}:${{REMOTE_BATCH_DIR}}/output/" \\
      "$LOCAL_BATCH_DIR/output/"
    rsync -av --progress \\
      "${{REMOTE}}:${{REMOTE_BATCH_DIR}}/logs/" \\
      "$LOCAL_BATCH_DIR/logs/" ;;
  *) echo "usage: $0 upload|monitor|fetch" >&2; exit 2 ;;
esac
"""
