from pathlib import Path

import pymupdf

from belegwerk_pdf2multiview.assemble import AssemblyResult, StructureRow
from belegwerk_pdf2multiview.profile import LrzGrobid
from belegwerk_pdf2multiview.words import EncodedToken

# Invented `[grobid.lrz]` values (CONTRACT-F F.6: no person's account or host in tests).
INVENTED_LRZ = LrzGrobid(
    account="tester",
    host="hpc.example.test",
    remote_root="/remote/tester/grobid_transport",
    grobid_src="/remote/tester/grobid/src/grobid-0.9.0",
    clusters="tiny",
    partition="tiny_std",
    java_module="jdk/0.0.1",
)
INVENTED_PROFILE = f"""
[library]
store = "invented-store"

[features]
ocr_languages = ["eng"]
grobid = "lrz"

[grobid.lrz]
account = "{INVENTED_LRZ.account}"
host = "{INVENTED_LRZ.host}"
remote_root = "{INVENTED_LRZ.remote_root}"
grobid_src = "{INVENTED_LRZ.grobid_src}"
clusters = "{INVENTED_LRZ.clusters}"
partition = "{INVENTED_LRZ.partition}"
java_module = "{INVENTED_LRZ.java_module}"
sandwich_archive = "archive"
"""


def write_profile(data: Path, text: str) -> Path:
    data.mkdir(parents=True, exist_ok=True)
    (data / "profile.toml").write_text(text, encoding="utf-8")
    return data


def synthetic_pdf(path: Path) -> None:
    document = pymupdf.open()
    page = document.new_page(width=300, height=400)
    page.insert_text((30, 50), "Synthetic paper source")
    document.save(path)
    document.close()


def assembly(text: str = "Hello world") -> AssemblyResult:
    token = EncodedToken(0, (30.0, 40.0, 80.0, 55.0), 0, len(text))
    provenance = (
        b'{"content_layer":"body","item":{"prov":[{"bbox":'
        b'{"b":40,"coord_origin":"BOTTOMLEFT","l":30,"r":80,"t":55},'
        b'"page_no":1}],"text":"Hello world"},"source_ref":"#/texts/0"}'
    )
    frame_payload = b'{"page_index":0,"schema":"pdf-page-frame-provenance-v1"}'
    rows = (
        StructureRow(
            "docling:role:#/texts/0",
            "role",
            0,
            len(text),
            role="text",
            source="docling",
            payload=provenance,
        ),
        StructureRow(
            "docling:page_text:0",
            "page_text",
            source="docling",
            payload=text.encode(),
            page_index=0,
        ),
        StructureRow(
            "page-frame:000000",
            "page_frame",
            source="pdf-page-dictionaries",
            payload=frame_payload,
            page_index=0,
            source_media_box=(0.0, 0.0, 300.0, 400.0),
            parsed_media_box=(0.0, 0.0, 300.0, 400.0),
        ),
    )
    return AssemblyResult(text, (token,), rows, 0, 0, 0)


def quality() -> dict[str, object]:
    return {"schema": "test", "pages": [{"page_index": 0, "ocr": False}]}
