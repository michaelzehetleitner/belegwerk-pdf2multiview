# Third-party notices

Original belegwerk-pdf2multiview application code and documentation: Copyright 2026 Michael Zehetleitner. Licensed under GNU Affero General Public License version 3 only (SPDX: AGPL-3.0-only); see LICENSE. Third-party components retain their own terms. Company use is allowed; input documents and ordinary user data remain private and are not relicensed as application source. Project contact: GitHub Issues.

This source copy contains no Python environment, dependency wheels, executable tools, model weights or private corpus. Install independently downloaded components intact with their upstream license files. Any future binary/container redistribution needs the licenses, notices and corresponding-source material for the exact files shipped; this inventory does not clear such a distribution.

## Dependency licensing status

The source-release review found compatible declared routes for MIT, BSD, Apache-2.0, Python Software Foundation and applicable Mozilla/lesser-license components. PyMuPDF/MuPDF uses its AGPL route; an alternative commercial license is optional. Keep all upstream notices. The inherited Secret Labs permissions in regex remain unresolved: [the upstream clarification question](https://github.com/mrabarnett/mrab-regex/issues/622). The maintainer accepts the documented uncertainty for this public source alpha while continuing clarification; an authoritative resolution is not a prerequisite for this source release. Compatibility remains unresolved. This acceptance does not clear redistribution of a bundled binary or container environment.

Docling's Heron model is Apache-2.0; the pinned TableFormer v2.3.0 model uses Community Data License Agreement Permissive 2.0. Neither model is bundled. OCR tools, Git, Dolt, uv and optional GROBID are installed separately and retain their own licenses. Development dependencies are included in the lock inventory; they are not needed for end-user runtime.

## Exact locked external package versions

The table includes platform-conditional and development entries; it does not claim every entry is installed on macOS. See uv.lock for markers, artifact URLs and hashes. Preserve each downloaded distribution's complete license tree.

| Package | Version |
|---|---|
| accelerate | 1.14.0 |
| annotated-doc | 0.0.5 |
| annotated-types | 0.8.0 |
| antlr4-python3-runtime | 4.9.3 |
| anyio | 4.14.2 |
| attrs | 26.1.0 |
| beautifulsoup4 | 4.15.0 |
| certifi | 2026.11.20 |
| charset-normalizer | 3.5.1 |
| click | 8.4.2 |
| colorama | 0.4.6 |
| colorlog | 6.12.0 |
| cuda-bindings | 13.3.1 |
| cuda-pathfinder | 1.6.1 |
| cuda-toolkit | 13.0.3.0 |
| defusedxml | 0.7.1 |
| dill | 0.4.1 |
| doclang | 0.7.3 |
| docling | 2.111.0 |
| docling-core | 2.92.0 |
| docling-ibm-models | 3.14.0 |
| docling-parse | 7.15.0 |
| docling-slim | 2.111.0 |
| et-xmlfile | 2.0.0 |
| faker | 40.36.0 |
| filelock | 4.3.2 |
| filetype | 1.2.0 |
| fsspec | 2026.7.0 |
| h11 | 0.16.0 |
| hf-xet | 1.6.0 |
| httpcore | 1.0.9 |
| httpx | 0.28.1 |
| huggingface-hub | 1.28.0 |
| idna | 3.19 |
| iniconfig | 2.3.0 |
| jinja2 | 3.1.6 |
| jsonlines | 4.0.0 |
| jsonref | 1.1.0 |
| jsonschema | 4.26.0 |
| jsonschema-specifications | 2025.9.1 |
| latex2mathml | 3.81.0 |
| lxml | 6.1.2 |
| mail-parser | 4.6.3 |
| markdown-it-py | 4.2.0 |
| marko | 2.2.4 |
| markupsafe | 3.0.3 |
| mdurl | 0.1.2 |
| mpire | 2.10.2 |
| mpmath | 1.3.0 |
| multiprocess | 0.70.19 |
| networkx | 3.6.1 |
| numpy | 2.5.2 |
| nvidia-cublas | 13.1.1.3 |
| nvidia-cuda-cupti | 13.0.85 |
| nvidia-cuda-nvrtc | 13.0.88 |
| nvidia-cuda-runtime | 13.0.96 |
| nvidia-cudnn-cu13 | 9.20.0.48 |
| nvidia-cufft | 12.0.0.61 |
| nvidia-cufile | 1.15.1.6 |
| nvidia-curand | 10.4.0.35 |
| nvidia-cusolver | 12.0.4.66 |
| nvidia-cusparse | 12.6.3.3 |
| nvidia-cusparselt-cu13 | 0.8.1 |
| nvidia-nccl-cu13 | 2.29.7 |
| nvidia-nvjitlink | 13.3.33 |
| nvidia-nvshmem-cu13 | 3.4.5 |
| nvidia-nvtx | 13.0.85 |
| omegaconf | 2.3.1 |
| opencv-python | 5.0.0.93 |
| openpyxl | 3.1.5 |
| packaging | 26.3 |
| pandas | 3.0.5 |
| pillow | 12.3.0 |
| pluggy | 1.6.0 |
| polyfactory | 3.3.0 |
| psutil | 7.2.2 |
| pyclipper | 1.4.0 |
| pydantic | 2.13.4 |
| pydantic-core | 2.46.4 |
| pydantic-settings | 2.15.0 |
| pygments | 2.21.0 |
| pylatexenc | 2.11 |
| pymupdf | 1.28.2 |
| pypdfium2 | 5.13.0 |
| pytest | 9.1.1 |
| python-dateutil | 2.9.0.post0 |
| python-docx | 1.2.0 |
| python-dotenv | 1.2.3 |
| python-pptx | 1.0.2 |
| pywin32 | 312 |
| pyyaml | 6.0.3 |
| rapidocr | 3.9.2 |
| referencing | 0.37.0 |
| regex | 2026.7.19 |
| requests | 2.34.2 |
| rich | 15.0.0 |
| rpds-py | 2026.6.3 |
| rtree | 1.4.1 |
| ruff | 0.16.4 |
| safetensors | 0.8.0 |
| scipy | 1.18.0 |
| semchunk | 3.2.5 |
| setuptools | 84.0.0 |
| shapely | 2.1.2 |
| shellingham | 1.5.4 |
| six | 1.17.0 |
| soupsieve | 2.9.2 |
| sympy | 1.14.0 |
| tabulate | 0.10.0 |
| tokenizers | 0.22.2 |
| torch | 2.13.0 |
| torchvision | 0.28.0 |
| tqdm | 4.70.0 |
| transformers | 5.8.1 |
| tree-sitter | 0.26.0 |
| tree-sitter-c | 0.24.2 |
| tree-sitter-javascript | 0.25.0 |
| tree-sitter-python | 0.25.0 |
| tree-sitter-typescript | 0.23.2 |
| triton | 3.7.1 |
| typer | 0.26.8 |
| typing-extensions | 4.16.0 |
| typing-inspection | 0.4.4 |
| tzdata | 2026.3 |
| urllib3 | 2.8.0 |
| websockets | 16.1.1 |
| xlsxwriter | 3.2.9 |
