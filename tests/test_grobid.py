from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from belegwerk_pdf2multiview.grobid import FLAGS, check_batch, stage_batch

from .helpers import INVENTED_LRZ


def _paper(store: Path, content: bytes, parsed: str | None = None) -> tuple[str, str]:
    digest = hashlib.sha256(content).hexdigest()
    doc_id = f"zot_{digest[:16]}"
    paper = store / "documents" / doc_id
    paper.mkdir(parents=True)
    (paper / "source.pdf").write_bytes(content)
    connection = sqlite3.connect(paper / "paper.sqlite")
    connection.execute(
        "CREATE TABLE receipt(source_sha256 TEXT, parsed_pdf_sha256 TEXT)"
    )
    connection.execute("INSERT INTO receipt VALUES (?, ?)", (digest, parsed or digest))
    connection.commit()
    connection.close()
    return doc_id, digest


def test_stage_and_check_round_trip(tmp_path: Path) -> None:
    store = tmp_path / "store"
    doc_id, digest = _paper(store, b"%PDF fixture")
    ids = tmp_path / "ids.txt"
    ids.write_text(f"doc_id\n{doc_id}\n", encoding="utf-8")

    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="grobid-lrz-test",
        doc_ids_file=ids,
        transport_root=tmp_path / "batches",
        grobid_pools=(),  # this fixture has no pool: stage everything
    )

    assert result.input_count == 1
    staged = next((result.batch_dir / "input").glob("*/*.pdf"))
    assert staged.name == f"{digest}.pdf"
    assert staged.read_bytes() == b"%PDF fixture"
    manifest = json.loads((result.batch_dir / "batch_manifest.json").read_text())
    assert manifest["parsed_pdf_sha256"] == [digest]
    assert manifest["grobid_config"]["flags"] == list(FLAGS)
    assert manifest["input_checksums_sha256"]
    assert "#SBATCH --array" in (result.batch_dir / "grobid_fulltext.slurm").read_text()
    assert check_batch(result.batch_dir, INVENTED_LRZ).input_count == 1


def test_stage_skips_existing_full_tei(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _, digest = _paper(store, b"%PDF already parsed")
    pool = tmp_path / "pool"
    tei = pool / digest / "grobid-0.9.0-crf-full" / "document.tei.xml"
    tei.parent.mkdir(parents=True)
    tei.write_text("<TEI/>", encoding="utf-8")

    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="grobid-lrz-skip",
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(pool,),
    )

    assert result.input_count == 0
    assert result.skipped_existing == 1
    assert check_batch(result.batch_dir, INVENTED_LRZ).input_count == 0


def test_check_rejects_changed_input(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _, digest = _paper(store, b"%PDF original")
    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="grobid-lrz-tamper",
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(),  # this fixture has no pool: stage everything
    )
    next((result.batch_dir / "input").glob("*/*.pdf")).write_bytes(b"changed")

    with pytest.raises(ValueError, match="digest mismatch"):
        check_batch(result.batch_dir, INVENTED_LRZ)


def test_ingestion_parsed_digest_does_not_change_transport_identity(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    parsed = "f" * 64
    _, source = _paper(store, b"%PDF OCR source", parsed)
    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="grobid-lrz-ocr",
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(),  # this fixture has no pool: stage everything
    )

    staged = next((result.batch_dir / "input").glob("*/*.pdf"))
    assert staged.name == f"{source}.pdf"
    assert (result.batch_dir / "input_checksums.sha256").read_text().startswith(source)
    checked = check_batch(result.batch_dir, INVENTED_LRZ).staged_pdfs[0]
    assert checked.parsed_sha256 == source
    assert checked.source_sha256 == source


def test_the_profiles_lrz_values_land_where_todays_constants_stood(
    tmp_path: Path,
) -> None:
    """Staged batches are compared by exact equality, so placement is byte-exact."""
    store = tmp_path / "store"
    _paper(store, b"%PDF placement")
    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="b1",
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(),
    )

    root = f"{INVENTED_LRZ.remote_root}/b1"
    manifest = json.loads((result.batch_dir / "batch_manifest.json").read_text())
    assert manifest["remote"] == {
        "backend": "lrz",
        "host": INVENTED_LRZ.host,
        "account": INVENTED_LRZ.account,
        "root": root,
    }
    slurm = (result.batch_dir / "grobid_fulltext.slurm").read_text()
    assert slurm.splitlines()[:13] == [
        "#!/bin/bash",
        "#SBATCH --job-name=grobid_fulltext",
        f"#SBATCH --clusters={INVENTED_LRZ.clusters}",
        f"#SBATCH --partition={INVENTED_LRZ.partition}",
        "#SBATCH --array=0-0%20",
        "#SBATCH --time=04:00:00",
        "#SBATCH --cpus-per-task=1",
        "#SBATCH --mem=16G",
        f"#SBATCH --output={root}/logs/grobid-%A_%a.out",
        f"#SBATCH --error={root}/logs/grobid-%A_%a.err",
        "set -euo pipefail",
        f"module load {INVENTED_LRZ.java_module}",
        f"GROBID_SRC={INVENTED_LRZ.grobid_src}",
    ]
    commands = (result.batch_dir / "remote_commands.sh").read_text()
    assert f"REMOTE={INVENTED_LRZ.endpoint}\nREMOTE_BATCH_DIR={root}\n" in commands
    assert f'"squeue --clusters={INVENTED_LRZ.clusters} -u \\$USER"' in commands
    checked = check_batch(result.batch_dir, INVENTED_LRZ)
    assert (checked.remote, checked.remote_batch_dir) == (INVENTED_LRZ.endpoint, root)


def test_check_refuses_a_batch_staged_for_another_account(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _paper(store, b"%PDF elsewhere")
    result = stage_batch(
        store,
        lrz=INVENTED_LRZ,
        batch_id="b2",
        all_missing=True,
        transport_root=tmp_path / "batches",
        grobid_pools=(),
    )
    other = dataclasses.replace(INVENTED_LRZ, account="someone-else")

    with pytest.raises(ValueError, match="unexpected LRZ destination"):
        check_batch(result.batch_dir, other)
