# Install PDF ingestion on a new Mac

The tested installation path for release `v0.1.0-alpha.6.1` on macOS with Apple Silicon
is the [Belegwerk installation guide](https://github.com/michaelzehetleitner/belegwerk-door/blob/v0.1.0-alpha.6.1/INSTALL.md).
Follow it for every installation step, including this component, search, the MCP server,
the viewer and Aussagewerk. Where this file and the guide differ, the guide is correct.

This file adds notes specific to PDF ingestion: the data directory and profile, a first
folder intake, the optional Zotero manifest and troubleshooting. These notes have not
been run as a separate installation test; the guide has.

## 1. Prerequisites

Install the external tools exactly as the guide describes. It installs OCRmyPDF 16.11.1
privately with uv and takes Tesseract, Ghostscript and qpdf from Homebrew. Do not install
OCRmyPDF with `brew install ocrmypdf`: Homebrew provides OCRmyPDF 17, which this release
was not tested with. Ingestion calls the `ocrmypdf` command found on the command path
and uses Tesseract for OCR, so check both in the shell that runs Belegwerk:

```sh
ocrmypdf --version
tesseract --list-langs
uv --version
```

Choose OCR language codes from `tesseract --list-langs`. The examples use `eng`; add
`deu` or another installed language when needed. Docling downloads its models on first
ingestion, so that first run needs internet access and additional disk space. Local
ingestion does not require an embedding-provider key.

## 2. Keep application code and personal data separate

Place this repository beside the other Belegwerk application repositories in a code
workspace. Each public repository includes ordinary copies of its contracts. The guide
installs this component; these commands install and check it alone from its checkout:

```sh
uv sync --locked --no-dev
uv run --locked --no-dev bw-ingest --help
```

Create a private data directory outside the checkout and set `BELEGWERK_DATA` in each
shell that runs Belegwerk. Without this variable the application uses `~/Belegwerk-Daten`.
The following commands use a new directory; keep an existing profile if you already have
one and edit only the needed keys.

```sh
export BELEGWERK_DATA="$HOME/Belegwerk-Daten"
mkdir -p "$BELEGWERK_DATA/library/stores"
```

In `$BELEGWERK_DATA/profile.toml`, set:

```toml
[paths]
stores = "library/stores"

[library]
store = "my-library"

[features]
ocr_languages = ["eng"]
grobid = "off"

[domain]
variant = "research"
```

Relative paths resolve from the data directory. The profile contains your installation's
configuration and remains private. The complete format is in
[CONTRACT-F.md](../CONTRACT-F.md).

## 3. Try a small folder of PDFs

Use a folder containing only PDFs you have permission to process:

```sh
uv run --locked --no-dev bw-ingest folder "/path/to/your/pdfs" --workers 1 --limit 3
```

The command recursively visits PDFs, ignores hidden files and folders, and writes to
`$BELEGWERK_DATA/library/stores/my-library`. Receipt fields retain the input file name,
relative folder and intake root. Check the JSON summary and the store's `runs/` records
before processing the rest:

```sh
uv run --locked --no-dev bw-ingest folder "/path/to/your/pdfs" --workers 1
```

Already ingested PDFs are skipped. Changed files produce new documents and appear under
`changed_since_intake`; missing inputs appear under `missing_from_folder`. Neither case
deletes earlier documents. Use the same absolute intake path on subsequent runs so the
folder comparison uses the same root.

## 4. Optional Zotero manifest

A basic batch manifest is UTF-8, tab-separated, with this header:

```text
pdf_path	item_key	attachment_key
```

Replace the displayed separators with actual tab characters. Each subsequent line names
an existing PDF, its Zotero parent item key and its PDF attachment key. An optional
fourth column named `doc_id` or `note` is also accepted. Work from a
consistent copy of `zotero.sqlite` when exporting from Zotero, and retain that copy outside
the application repositories. Never publish a real-library manifest as an example.

```sh
uv run --locked --no-dev bw-ingest batch "/path/to/manifest.tsv" --workers 1
```

The folder workflow needs no Zotero export. Search uses the folder receipt metadata when
its profile selects `library.metadata_source = "files"`; see the companion search guide
for those settings.

## 5. Continue with search

Install the companion search and door repositories using the
[complete installation guide](https://github.com/michaelzehetleitner/belegwerk-door/blob/v0.1.0-alpha.6.1/INSTALL.md). Start with lexical search
and embedding disabled. Provider embeddings are optional, require your own credentials
and can incur charges.

## Troubleshooting

| Symptom | Next step |
|---|---|
| Missing OCR language | Install the relevant Tesseract language and check `tesseract --list-langs`. |
| Missing profile key | Set the named key in the profile under `BELEGWERK_DATA`; an explicit output path does not replace the required OCR-language setting. |
| Model download fails | Check network access; downloaded models are cached for later runs. |
| Writer lock is held | Check whether another ingestion is active. Inspect a stale lock before removing it; never remove an active writer's lock. |
| Batch header is rejected | Use the required first three column names with actual tab separators; an optional fourth column may be `doc_id` or `note`. |

GROBID is optional and remains disabled in this guide. Its current remote backend needs
your own configured Slurm installation; see [GROBID.md](GROBID.md).
