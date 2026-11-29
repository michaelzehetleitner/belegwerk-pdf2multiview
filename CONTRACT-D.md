# Contract D — ingestion (v1, 2026-08-21)

`belegwerk-pdf2multiview` turns ONE PDF into ONE paper directory that satisfies **Contract A**
(`CONTRACT-A.md`, provided here).
Contract A is this repository's **output** contract: every table, column, encoding and
invariant written there is what this repo must produce — nothing less, and additively more
only by amendment. Validation uses invented fixtures or an explicitly selected external acceptance store; no reference corpus is shipped.

## D.1 Input

```
ingest(pdf: Path, *, item_key: str | None, attachment_key: str | None, zotero_library_id: str | None,
       out_store: Path, workers: int = 1) -> IngestResult
```
`out_store` is a Contract A store root (`store-format.json` + `documents/`). The paper directory
name is `zot_<sha256(pdf)[:16]>`; `source.pdf` is the ORIGINAL PDF byte-for-byte.

*Interface addition:* `ingest` also takes `source_root: Path | None`
and records `source_name` / `source_folder` in the receipt (Contract A §A.3). A folder intake
(`bw-ingest folder <dir>`) walks `<dir>` for PDFs, in name order, with an optional `--limit`, and
passes `<dir>` as `source_root`; Zotero keys stay empty.

## D.2 Stages (one paper)

1. **Text-layer assessment, per page** — cheap pre-tells (glyph/garble statistics, text density,
   font sanity) decide which pages need OCR. No OCR pass is run to decide whether to OCR.
2. **OCR routing** — only flagged pages are OCR'd (`ocrmypdf --pages …`, `--force-ocr`/`--redo-ocr`
   as the pre-tell says) into a working sandwich; native pages keep their text layer. A paper
   with no flagged page is `route = native`; any flagged page ⇒ `route = ocr` (receipt keeps the
   per-page decisions).  **The criterion** : a page is
   flagged when (i) it has no extractable text at all, or (ii) its text layer fails the pre-tells —
   garble ratio (replacement/private-use/unmapped glyphs), dictionary-hit rate of tokens, token
   length distribution, digit/punctuation density, font ToUnicode sanity — beyond the router's
   thresholds. The expensive oracle ("OCR the page and compare both texts") is kept ONLY as an
   offline calibration tool (`bw-ingest calibrate-ocr`), never run inline per paper.
   **Single OCR source**: on flagged pages BOTH the text (via docling reading the sandwich) AND
   the word boxes (PyMuPDF over the same sandwich) come from the one ocrmypdf/Tesseract layer —
   the old pipeline used docling's internal OCR for text and a separate Tesseract run for boxes,
   so its tokens never matched its text on the OCR route; this design removes that by construction.
3. **ONE docling pass** over the working PDF: layout + reading order + table structure; OCR only
   for image-only regions (`do_ocr=True, force_full_page_ocr=False`); **no** picture description,
   **no** formula/code enrichment (Contract A does not consume them). Models are created once
   per worker process and reused across papers.
4. **Word boxes** from PyMuPDF (`page.get_text("words")`) over the working PDF → the `tokens`
   table (Contract A §A.5 encoding); page frames from the PDF page dictionaries.
5. **Assembly** — the measured rules of the earlier pipeline's assembly (reading order over the docling
   body tree, one paragraph per item, blank line between units, furniture excluded, de-hyphenation
   at line breaks with the attested-compound rule, caption/table serialisation, page_text rows,
   role rows with offsets and `prov` page/bbox) → `text`, `structure` (+ the docling
   `document.json`, gzipped, as an optional sidecar `observations/docling.json.gz`).
6. **Receipt** — `source_sha256`, `route`, `parsed_pdf_sha256`, `recipe_version` (this repo's own,
   e.g. `ingest-v1`), `recipe_config_digest` (sha256 of the docling/ocr options actually used),
   `engine_versions` JSON, `text_sha256`, Zotero keys, `quality_verdicts` JSON (per-page OCR
   decisions + text-layer statistics), `built_at`. **No** identity records, version heads,
   dependency graphs, evidence pins.
7. **Write** atomically: build in `documents/.staging/<doc_id>/`, validate, rename into place; a
   paper already present is skipped unless `--replace`.
8. **GROBID is NOT run inside `ingest`.** `ingest` appends the paper to `grobid-input.txt` in the
   store root (the operator — the person who runs the installation — runs the GROBID batch, §D.2a); a later `attach-tei <paper_dir> <tei.xml>` fills
   `references` (bibliography entries with the Contract A field shapes, citation markers) and
   adds `heading`/`section`/`caption`/`figure` rows with `source='tei'` — additively, never
   touching existing rows.

## D.2a GROBID (separate, operator-gated) stage

GROBID enrichment is a separate batch flow owned by this repository, not another ingestion pass.
Offline `grobid stage` selects Contract A paper directories by document identifier, stages their
`source.pdf` bytes under the parsed-PDF SHA-256, and writes an interoperable batch manifest,
checksums, Slurm array and remote command script. Offline `grobid check` validates that transport
bundle. The only network boundary is `grobid errand`: it refuses to run without explicit operator
confirmation, then performs the resumable SSH/rsync/Slurm submission and verified fetch. Offline
`grobid finish` imports returned TEI from the batch itself into this repository's GROBID pool and
idempotently attaches it to every matching paper in the selected Contract A store.

## D.3 Validation (tests, and the definition of done for the first slice)

- **Contract A checks** (a mechanical list):
  schema string, doc id, both files, tables, one non-empty `text` row, docling `role` rows with
  offsets, page frames, receipt fields, offsets in code points, `tokens` encoding.
- **Differential test against the reference store**: for N papers already in
  a profile-selected external reference store, ingest the same `source.pdf` and compare with the
  stored `paper.sqlite`: `text` similarity (difflib ratio ≥ 0.98 on native-route papers; OCR-route
  papers reported, not gated, because page-level OCR is *expected* to differ), role-row coverage
  of text (± 5 points), heading count (± 20 %), table count, page count exact. Every difference
  above threshold is listed with a 120-char excerpt — it is either a bug or an improvement, and
  the operator decides.
- **Cost is a test**: per-paper wall time and per-page time printed per paper and aggregated;
  the first slice states its measured time per page next to the earlier pipeline's.

## D.4 Signals, lanes and fusion — the stance

Contract A is the product; inside this repo a *lane* is an optional producer of candidate
signals, each row stamped with its `source`. Rules: (1) docling's single pass is the spine (text,
reading order, roles, tables); (2) a lane earns its place by a measured quality gain per unit cost
— cheap candidate producers may stay on by default (e.g. `pymupdf4llm` headings, ≈ seconds/paper,
as a third heading source), expensive ones (a second docling run, pp-doclayout, pdfjs) are off
unless a measurement says otherwise; (3) **fusion happens in the consumer**, not here: the cutter's
outline fusion already votes across heading sources (docling / pymupdf4llm / tei / pdf_outline),
and any future text-fusion or "descend through lanes" fallback (docling fails a page → PyMuPDF
text) is a consumer rule over stamped candidates; (4) every lane's per-paper cost is printed, so
the operator can switch lanes on or off by number, not by faith.

## D.5 On-demand enrichment (later, additive)

Picture description and formula/code enrichment are **not** run at ingestion. Later, for papers
the operator works with intensively, `bw-ingest enrich <doc_id> [--pictures] [--formulas]` re-runs
docling on that paper with the enrichment models on and writes the results additively (a new
`enrichments` table or sidecar, Contract A amendment at that time) so the search repo can index
figure descriptions as `figure` chunks and the door can return them. Per-paper cost: minutes,
paid only for the chosen papers.

## D.6 Non-goals (v1)

Cutting, embedding, indexing (belegwerk-search); the fat store and its observation retention;
recipe identity law; wave queue machinery; any GROBID call; llamaparse/pdfjs/pp-doclayout/
pymupdf4llm lanes (their outputs are not consumed by Contract A — pymupdf4llm headings may be
re-added later if the outline quality in use asks for them).
