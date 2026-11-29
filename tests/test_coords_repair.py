import hashlib
import json
import sqlite3
from pathlib import Path

from belegwerk_pdf2multiview.cli import main
from belegwerk_pdf2multiview.coords_repair import (
    has_damaged_coords,
    repair_coords,
    repair_coords_value,
    repair_tei_bytes,
)
from belegwerk_pdf2multiview.grobid_finish import GROBID_RECIPE, finish_batch
from belegwerk_pdf2multiview.tei import attach_tei_file
from belegwerk_pdf2multiview.writer import publish_paper

from .helpers import assembly, quality, synthetic_pdf

CLEAN = "1,68.64,81.37,292.80,9.85"
DAMAGED = "1,68,64,81,37,292,80,9,85"

# A section, a heading and a bibliography entry, so that both places the store keeps a
# copy are exercised: `attributes.coords` on a structure row, `coords` on a reference.
TEI = f"""<?xml version="1.0" encoding="UTF-8"?>
<TEI xmlns="http://www.tei-c.org/ns/1.0">
  <text><body><div coords="{DAMAGED}">
    <head coords="2,10,50,20,25,30,00,9,85;2,40,50,20,25,30,00,9,85">Introduction</head>
    <p>Shared text.</p></div></body>
  <back><div type="references"><listBibl>
    <biblStruct xml:id="b0" coords="3,11,10,22,20,33,30,44,40"><analytic>
      <title>A useful paper</title></analytic>
      <note type="raw_reference">A useful paper.</note></biblStruct>
  </listBibl></div></back></text>
</TEI>
"""

# What a correct locale would have written for each of the three values above.
REPAIRS = {
    DAMAGED: CLEAN,
    "2,10,50,20,25,30,00,9,85;2,40,50,20,25,30,00,9,85": (
        "2,10.50,20.25,30.00,9.85;2,40.50,20.25,30.00,9.85"
    ),
    "3,11,10,22,20,33,30,44,40": "3,11.10,22.20,33.30,44.40",
}


def repaired_tei() -> str:
    text = TEI
    for damaged, clean in REPAIRS.items():
        text = text.replace(damaged, clean)
    return text


def test_a_single_damaged_fragment_is_reconstructed() -> None:
    result = repair_coords_value(DAMAGED)
    assert result.value == CLEAN
    assert (result.repaired, result.refused) == (1, 0)


def test_each_fragment_of_a_multi_fragment_value_is_repaired_independently() -> None:
    """A value may hold several rectangles; each is judged on its own shape."""
    both = repair_coords_value(f"{DAMAGED};2,1,50,2,60,3,70,4,80")
    assert both.value == f"{CLEAN};2,1.50,2.60,3.70,4.80"
    assert (both.repaired, both.refused) == (2, 0)

    mixed = repair_coords_value(f"{CLEAN};{DAMAGED};1,2,3,4,5,6,7")
    assert mixed.value == f"{CLEAN};{CLEAN};1,2,3,4,5,6,7"
    assert (mixed.repaired, mixed.refused) == (1, 1)


def test_a_fragment_of_the_wrong_shape_is_left_alone_and_counted() -> None:
    """More numbers than a rectangle has, but not the damage: never guessed at."""
    for wrong in ("1,2,3,4,5,6,7", "1,2,3,4,5,6,7,8,9,10,11", "1,2,3,4,5,6"):
        result = repair_coords_value(wrong)
        assert result.value == wrong
        assert (result.repaired, result.refused) == (0, 1)


def test_an_already_clean_value_is_untouched_and_not_counted() -> None:
    for clean in (CLEAN, f"{CLEAN};2,1.50,2.60,3.70,4.80", "1,2,3,4,5", "", "1,2"):
        result = repair_coords_value(clean)
        assert result.value == clean
        assert (result.repaired, result.refused) == (0, 0)


def test_a_negative_coordinate_keeps_its_sign() -> None:
    """331 pool values carry a minus; the sign belongs to the whole part, never the
    fraction, and the repair must not lose it."""
    result = repair_coords_value("1,-0,15,-0,00,595,62,118,65")
    assert result.value == "1,-0.15,-0.00,595.62,118.65"
    assert (result.repaired, result.refused) == (1, 0)


def test_a_repaired_tei_differs_from_the_original_in_its_coordinates_only() -> None:
    original = repaired_tei().encode()
    damaged = TEI.encode()
    assert has_damaged_coords(damaged)
    restored, counts = repair_tei_bytes(damaged)
    assert restored == original
    assert counts.values_repaired == 3
    assert counts.fragments_repaired == 4
    assert (counts.values_refused, counts.fragments_refused) == (0, 0)
    assert not has_damaged_coords(restored)
    unchanged, nothing = repair_tei_bytes(original)
    assert unchanged is original
    assert nothing.values_repaired == 0


def _library(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A store where `pool_for` finds the pool: <library>/var/stores/<name>."""
    store = tmp_path / "library" / "var" / "stores" / "test-store"
    pool = tmp_path / "library" / "var" / "grobid" / "pool"
    source = tmp_path / "one.pdf"
    synthetic_pdf(source)
    paper = publish_paper(
        store,
        source,
        source,
        assembly("Introduction\n\nShared text.\n\nA useful paper."),
        route="native",
        recipe_config={"test": True},
        engine_versions={"test": "1"},
        quality_verdicts=quality(),
        docling_document=None,
        update_grobid_input=False,
    ).paper_dir
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    pooled = pool / digest / GROBID_RECIPE / "document.tei.xml"
    pooled.parent.mkdir(parents=True)
    pooled.write_text(TEI, encoding="utf-8")
    attach_tei_file(paper, pooled)
    return store, pool, paper


def _stored_coords(paper: Path) -> list[str]:
    connection = sqlite3.connect(f"file:{paper / 'paper.sqlite'}?mode=ro", uri=True)
    try:
        rows = [
            *connection.execute("SELECT payload FROM structure WHERE source='tei'"),
            *connection.execute('SELECT payload FROM "references"'),
        ]
    finally:
        connection.close()
    found = []
    for (payload,) in rows:
        value = json.loads(bytes(payload).decode())
        coords = value.get("coords") or (value.get("attributes") or {}).get("coords")
        if coords:
            found.append(coords)
    return sorted(found)


def _fingerprint(store: Path, pool: Path) -> dict[str, tuple[int, int, bytes]]:
    paths = [*pool.rglob("*"), *(store / "documents").rglob("*")]
    return {
        str(path): (path.stat().st_mtime_ns, path.stat().st_size, path.read_bytes())
        for path in sorted(paths)
        if path.is_file()
    }


def test_repair_coords_repairs_the_pool_and_the_stored_projection(
    tmp_path: Path,
) -> None:
    """A repaired pool alone changes nothing for a paper already attached."""
    store, pool, paper = _library(tmp_path)
    pooled = next(pool.rglob("document.tei.xml"))
    assert has_damaged_coords(pooled.read_bytes())
    assert any(DAMAGED in value for value in _stored_coords(paper))

    report = repair_coords(store)

    assert report.dry_run is False
    assert report.pool == str(pool.resolve())
    assert (report.pool_half.files_scanned, report.pool_half.files_repaired) == (1, 1)
    assert report.pool_half.counts.values_repaired == 3
    assert report.pool_half.counts.fragments_repaired == 4
    assert report.pool_half.counts.fragments_refused == 0
    assert (report.store_half.papers_scanned, report.store_half.papers_repaired) == (
        1,
        1,
    )
    assert report.store_half.rows_repaired == 3
    assert report.store_half.counts.fragments_repaired == 4
    assert report.bytes_rewritten > 0

    assert not has_damaged_coords(pooled.read_bytes())
    assert pooled.read_text(encoding="utf-8") == repaired_tei()
    assert _stored_coords(paper) == [
        "1,68.64,81.37,292.80,9.85",
        "2,10.50,20.25,30.00,9.85;2,40.50,20.25,30.00,9.85",
        "3,11.10,22.20,33.30,44.40",
    ]

    again = repair_coords(store)
    assert again.pool_half.files_repaired == 0
    assert again.store_half.papers_repaired == 0
    assert again.bytes_rewritten == 0


def test_a_dry_run_reports_the_same_counts_and_writes_nothing(tmp_path: Path) -> None:
    store, pool, paper = _library(tmp_path)
    before = _fingerprint(store, pool)

    dry = repair_coords(store, dry_run=True)

    assert dry.dry_run is True
    assert dry.bytes_rewritten == 0
    assert _fingerprint(store, pool) == before

    real = repair_coords(store)
    assert (dry.pool_half.files_scanned, dry.pool_half.files_repaired) == (
        real.pool_half.files_scanned,
        real.pool_half.files_repaired,
    )
    assert dry.pool_half.counts == real.pool_half.counts
    assert dry.store_half.counts == real.store_half.counts
    assert dry.store_half.rows_repaired == real.store_half.rows_repaired
    assert dry.store_half.papers_repaired == real.store_half.papers_repaired


def test_the_command_prints_the_counts_and_honours_dry_run(
    tmp_path: Path, capsys
) -> None:
    store, pool, _paper = _library(tmp_path)
    before = _fingerprint(store, pool)

    assert main(["grobid", "repair-coords", str(store), "--dry-run"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["dry_run"] is True
    assert report["files_scanned"] == 1
    assert report["files_repaired"] == 1
    assert report["pool_values_repaired"] == 3
    assert report["pool_fragments_repaired"] == 4
    assert report["pool_values_refused_wrong_shape"] == 0
    assert report["papers_repaired"] == 1
    assert report["rows_repaired"] == 3
    assert report["bytes_rewritten"] == 0
    assert _fingerprint(store, pool) == before

    assert main(["grobid", "repair-coords", str(store)]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["dry_run"] is False
    assert done["bytes_rewritten"] > 0
    assert not has_damaged_coords(next(pool.rglob("document.tei.xml")).read_bytes())


def test_one_paper_that_will_not_take_the_update_does_not_abort_the_rest(
    tmp_path: Path,
) -> None:
    """`finish_batch` already rules that one bad paper must not hold the others."""
    store, pool, paper = _library(tmp_path)
    (paper / "source.pdf").unlink()

    report = repair_coords(store)

    assert report.pool_half.files_repaired == 1
    assert report.store_half.papers_repaired == 0
    assert [name.split(":")[0] for name in report.store_half.failures] == [paper.name]
    assert any(DAMAGED in value for value in _stored_coords(paper))
    assert main(["grobid", "repair-coords", str(store)]) == 1


def test_a_dry_run_runs_while_a_writer_holds_the_lock(tmp_path: Path) -> None:
    """A dry run is a reader: it must not queue behind a running ingest."""
    from belegwerk_pdf2multiview.writer import store_writer_lock

    store, _pool, _paper = _library(tmp_path)
    with store_writer_lock(store):
        report = repair_coords(store, dry_run=True)
    assert report.pool_half.files_repaired == 1


def _batch(tmp_path: Path, digest: str, tei: str) -> Path:
    batch = tmp_path / "batch"
    (batch / "output").mkdir(parents=True, exist_ok=True)
    (batch / "batch_manifest.json").write_text(
        json.dumps({"parsed_pdf_sha256": [digest]}), encoding="utf-8"
    )
    (batch / "output" / f"{digest}.tei.xml").write_text(tei, encoding="utf-8")
    return batch


def test_a_still_malformed_batch_output_never_replaces_a_repaired_pool_file(
    tmp_path: Path,
) -> None:
    """The clean file wins in both directions.

    `grobid repair-coords` may have repaired the pool since the batch was produced, so
    re-importing that batch must not report a conflict, and must not put the damage
    back: the pooled file is the batch output with its coordinates repaired.
    """
    store, pool, _paper = _library(tmp_path)
    repair_coords(store)
    digest = next(pool.iterdir()).name

    rows = finish_batch(_batch(tmp_path, digest, TEI), store, pool=pool)

    assert [row.pool_status for row in rows] == ["present"]
    pooled = pool / digest / GROBID_RECIPE / "document.tei.xml"
    assert not has_damaged_coords(pooled.read_bytes())


def test_a_batch_output_that_differs_beyond_its_coordinates_is_still_a_conflict(
    tmp_path: Path,
) -> None:
    store, pool, _paper = _library(tmp_path)
    repair_coords(store)
    digest = next(pool.iterdir()).name

    other = TEI.replace("A useful paper", "A different paper")
    rows = finish_batch(_batch(tmp_path, digest, other), store, pool=pool)

    assert [row.pool_status for row in rows] == ["conflict"]
    pooled = pool / digest / GROBID_RECIPE / "document.tei.xml"
    assert b"A useful paper" in pooled.read_bytes()


def test_a_clean_batch_output_still_replaces_a_malformed_pool_file(
    tmp_path: Path,
) -> None:
    store, pool, _paper = _library(tmp_path)
    digest = next(pool.iterdir()).name

    clean = repaired_tei()
    rows = finish_batch(_batch(tmp_path, digest, clean), store, pool=pool)

    assert [row.pool_status for row in rows] == ["repaired"]
    pooled = pool / digest / GROBID_RECIPE / "document.tei.xml"
    assert pooled.read_text(encoding="utf-8") == clean
