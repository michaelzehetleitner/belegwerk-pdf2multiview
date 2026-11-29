# Optional GROBID enrichment

GROBID supplies bibliographic and citation information as TEI XML after PDF ingestion.
The supported backend is an explicitly configured remote Slurm installation, selected
by the historical profile value `features.grobid = "lrz"`. GROBID is off by default.
This advanced workflow is separate from the first local installation and has not been
retested against a remote installation for this public alpha.

## Configuration and privacy

Configure your own account, host, remote batch directory, GROBID source directory,
cluster, partition and Java module in `[grobid.lrz]`. The exact required keys are
`account`, `host`, `remote_root`, `grobid_src`, `clusters`, `partition`, `java_module` and
`sandwich_archive`; see [CONTRACT-F.md](../CONTRACT-F.md). Do not use another person's
account or publish your profile. Authentication remains in your own SSH configuration.

Remote processing sends selected PDF contents to the configured host. Run it only for
documents that may be transferred there. Local ingestion and local search need no GROBID
account and make no GROBID network requests.

## 1. Stage offline

Select document identifiers from your own store, one per line, or select missing TEI:

```sh
uv run --locked --no-dev bw-ingest grobid stage "/path/to/store"   --doc-ids "/path/to/documents.txt" --batch-id "example-batch"
# Alternatively:
uv run --locked --no-dev bw-ingest grobid stage "/path/to/store"   --all-missing --batch-id "example-batch"
```

The TEI pool must exist before staging. The pool and batch directories resolve from the
store's library root, as described in [CONTRACT-A.md](../CONTRACT-A.md). They do not
depend on the current working directory. The batch contains manifests, staged PDFs and
a rendered remote script. Staged filenames use the SHA-256 of the bytes being sent.

Transport chooses a retained `repaired.pdf` first. For an OCR paper without that file,
it may use an optional read-only archive at `<sandwich_archive>/<doc_id>/ocrmypdf/ocr.pdf`
when the source has fewer than 1,000 extractable characters. Otherwise it uses
`source.pdf`. An absent archive is skipped. Supply its configured path or pass
`--sandwich-archive "/path/to/optional/archive"`; do not point it at unrelated documents.
A paper is skipped when the pool already holds the TEI for the corresponding source,
parsed or selected transport digest.

## 2. Check offline

```sh
uv run --locked --no-dev bw-ingest grobid check "/path/to/batch"
```

This validates manifests, payloads, checksums, the Slurm array and the remote script
without a network connection. Review the selected transport files and configured host
before proceeding.

## 3. Run the remote errand

```sh
uv run --locked --no-dev bw-ingest grobid errand "/path/to/batch" --operator-confirm
```

This is the networked stage: it uploads through `rsync`, submits and checks a Slurm array
through SSH, fetches output and verifies digests. Its receipt makes repeated invocations
resume verified progress. `--operator-confirm` is required. A running job returns exit
status 3; invoke the same command later to advance the next stage. Authentication must
already be usable, or the operator must handle any SSH prompt.

The recipe is GROBID 0.9.0, the `crf` engine and the `full` profile. The remote script
sets explicit PDF parsing limits, a 16 GB Slurm allocation, a 6 GB Java heap and a
four-hour job limit. Confirm that your host supports the rendered script and configured
modules; these limits have not been validated against your installation.

## 4. Finish offline

```sh
uv run --locked --no-dev bw-ingest grobid finish "/path/to/batch" "/path/to/store"
```

The command imports verified TEI into the library's pool and attaches it to matching
paper stores. It matches source and parsed receipts, falling back to the batch's own
input manifest when the sent archive PDF has a different digest. It is idempotent.
Per-paper failures are reported without preventing other usable output from being
attached. Rebuild the affected search index afterwards.

## 5. Repair malformed coordinates offline

```sh
uv run --locked --no-dev bw-ingest grobid repair-coords "/path/to/store" --dry-run
```

A comma-decimal locale can write malformed TEI rectangles. The repair restores only
the unambiguous shape: a page number followed by four whole/fraction pairs. Other
shapes are retained and counted. Remove `--dry-run` after reviewing the report to repair
both pooled TEI and the paper's attached rows. A write uses the one-writer store lock;
a dry run takes no lock and writes nothing. Rebuild changed papers in the search index.
Use `grobid stage --redo-malformed-coords` for malformed coordinates that need a new
GROBID extraction instead of a local repair.

Keep batch receipts and retained repaired PDFs in private backups. This workflow never
requires publishing a corpus, transport batch, account configuration or generated TEI.
