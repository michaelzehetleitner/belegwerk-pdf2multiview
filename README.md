# Belegwerk PDF ingestion

Belegwerk PDF ingestion converts local PDFs into a paper store containing source PDFs,
page text, word coordinates, document structure and processing receipts. It checks each
page's text layer, runs OCR where needed, performs one Docling pass without enrichment,
and publishes each paper atomically. Optional GROBID enrichment adds bibliography and
citation information.

This public alpha is intended for academic work. Commercial use is permitted under
GNU Affero General Public License version 3 only. Your PDFs, configuration and generated
stores remain in your own local data directory; sharing application source does not
require publishing those documents.

The first supported installation is macOS on Apple Silicon. See
[Installation](docs/SETUP-NEW-MACHINE.md) for this component and the companion
[Belegwerk installation guide](https://github.com/michaelzehetleitner/belegwerk-door/blob/v0.1.0-alpha.6.1/INSTALL.md)
for the complete, tested workflow.
The application repositories are installed side by side; this checkout contains its
own copies of the relevant file-format contracts.

## Configuration and a first intake

Set `BELEGWERK_DATA` to your private data directory. Its `profile.toml` supplies the store
name and OCR languages; configuration and generated data belong outside the code checkout.
See [CONTRACT-F.md](CONTRACT-F.md) for the profile format. Start with a small set of PDFs
you have permission to process:

```sh
uv run --locked --no-dev bw-ingest folder "/path/to/your/pdfs" --workers 1 --limit 3
```

The command reports per-paper processing results and measured wall time. It skips PDFs
already ingested and keeps existing documents when source files change or disappear.
Batch intake also accepts a tab-separated manifest with the exact columns `pdf_path`,
`item_key` and `attachment_key`. Run `uv run --locked --no-dev bw-ingest --help` for commands.

The resulting paper directory follows [CONTRACT-A.md](CONTRACT-A.md); ingestion rules are
in [CONTRACT-D.md](CONTRACT-D.md). Search and MCP serving are provided by the separate
`belegwerk-search` and `belegwerk-door` repositories. Optional remote GROBID processing
is described in [docs/GROBID.md](docs/GROBID.md).

## Development

```sh
uv sync --locked
uv run --locked pytest
uv run --locked ruff check src tests
uv run --locked ruff format --check src tests
uv run --locked python scripts/loc.py
```

### For maintainers: privacy check before pushing

Maintainers who push a public copy activate the supplied privacy check first:

```sh
git config core.hooksPath .githooks
python3 scripts/check_public_release_files.py
```

## Licence and support

Original application material is licensed under GNU Affero General Public License
version 3 only; see [LICENSE](LICENSE). Dependencies and bundled third-party material
retain their own licences; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Michael Zehetleitner maintains the project. Report bugs and ask for support through
[GitHub Issues](https://github.com/michaelzehetleitner/belegwerk-pdf2multiview/issues).
