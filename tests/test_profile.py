"""The profile reader (CONTRACT-F F.3) and how `bw-ingest` resolves what it reads.

All profile values are invented. English and German OCR-language codes also test
compatibility with the existing ingestion-recipe digest.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from belegwerk_pdf2multiview import batch, cli, grobid
from belegwerk_pdf2multiview.cli import ingest_recipe, main
from belegwerk_pdf2multiview.profile import (
    LRZ_KEYS,
    ProfileError,
    data_folder,
    read_profile,
)
from belegwerk_pdf2multiview.writer import recipe_config_digest

from .helpers import INVENTED_LRZ, INVENTED_PROFILE, write_profile

# Existing recipe digests for three invocation sets, retained for compatibility.
TODAYS_RECIPE_DIGESTS = {
    (): "e1b11b6a4073b167b3cde4a0ab454a522c6139c0adfacfb579436b33a85fdb18",
    (("force", (0, 2)), ("redo", (5,))): (
        "3f1da94aa50e143607646e7ef9aebbcae8c9ace7c1bd62f704bcdd669cdf4bbd"
    ),
    (("redo", (1, 3, 4)),): (
        "2fc7ca3a44fab4ab8f064c771b172de48a421cbfa07db40ac9338848b7ec7b19"
    ),
}


def _env(data: Path) -> dict[str, str]:
    return {"BELEGWERK_DATA": str(data)}


def test_the_data_folder_is_the_environment_variable_else_the_home_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert data_folder({}) == tmp_path / "home" / "Belegwerk-Daten"
    elsewhere = data_folder({"BELEGWERK_DATA": "~/elsewhere"})
    assert elsewhere == tmp_path / "home" / "elsewhere"
    assert data_folder(_env(tmp_path / "data")) == tmp_path / "data"


def test_no_profile_refuses_every_person_value_by_its_key(tmp_path: Path) -> None:
    profile = read_profile(_env(tmp_path / "empty"))

    assert not profile.found
    with pytest.raises(ProfileError, match=r"library\.store.*no profile at"):
        profile.store("bw-ingest one without --out")
    with pytest.raises(ProfileError, match=r"features\.ocr_languages"):
        profile.ocr_languages()
    with pytest.raises(ProfileError, match="GROBID is off"):
        profile.lrz("bw-ingest grobid stage")
    # Generic defaults are switches and the folder layout, never a person's value.
    assert profile.grobid() == "off"
    assert profile.variant() == "research"
    assert profile.stores() == tmp_path / "empty" / "library" / "stores"


def test_paths_are_relative_to_the_data_folder_and_tilde_is_expanded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    data = write_profile(
        tmp_path / "data",
        '[paths]\nstores = "~/stores"\n[library]\nstore = "s"\n'
        '[grobid.lrz]\nsandwich_archive = "old/sandwiches"\n',
    )
    profile = read_profile(_env(data))

    assert profile.store("test") == tmp_path / "home" / "stores" / "s"
    assert profile.sandwich_archive("test") == data / "old" / "sandwiches"


def test_unknown_keys_are_ignored_and_other_sections_are_not_kept(
    tmp_path: Path,
) -> None:
    data = write_profile(
        tmp_path / "data",
        '[person]\nname = "Invented Person"\n[services]\ndoor_port = 1\n'
        '[library]\nstore = "s"\nindex_profile = "x"\nfuture_key = 1\n'
        '[features]\nembeddings = "openai"\nocr_languages = ["fra"]\n'
        '[domain]\nvariant = "legal"\n',
    )
    profile = read_profile(_env(data))

    assert set(profile.sections) == {"library", "features", "domain"}
    assert profile.sections["library"] == {"store": "s"}
    assert profile.ocr_languages() == ("fra",)
    assert profile.variant() == "legal"


@pytest.mark.parametrize("missing", LRZ_KEYS)
def test_a_missing_lrz_key_is_named(tmp_path: Path, missing: str) -> None:
    lines = [
        line
        for line in INVENTED_PROFILE.splitlines()
        if not line.startswith(f"{missing} =")
    ]
    profile = read_profile(_env(write_profile(tmp_path / "d", "\n".join(lines))))

    with pytest.raises(ProfileError, match=rf"grobid\.lrz\.{missing}\b"):
        profile.lrz("bw-ingest grobid check")


@pytest.mark.parametrize(
    ("text", "read", "key"),
    [
        ('[features]\nocr_languages = "eng+deu"\n', "ocr_languages", "features"),
        ("[features]\nocr_languages = []\n", "ocr_languages", "features"),
        ('[features]\nocr_languages = ["e g"]\n', "ocr_languages", "features"),
        ('[features]\ngrobid = "on"\n', "grobid", "features.grobid"),
        ('[library]\nstore = "a/b"\n', "store", "library.store"),
        ('[domain]\nvariant = "x"\n', "variant", "domain.variant"),
    ],
)
def test_malformed_values_refuse_by_key(
    tmp_path: Path, text: str, read: str, key: str
) -> None:
    profile = read_profile(_env(write_profile(tmp_path / "d", text)))
    arguments = ("test",) if read == "store" else ()

    with pytest.raises(ProfileError, match=key.replace(".", r"\.")):
        getattr(profile, read)(*arguments)


def test_an_unreadable_profile_is_named(tmp_path: Path) -> None:
    data = write_profile(tmp_path / "d", "[library\n")
    with pytest.raises(ProfileError, match="profile.toml cannot be read"):
        read_profile(_env(data))


def test_the_operators_languages_reproduce_todays_recipe_digest(
    tmp_path: Path,
) -> None:
    data = write_profile(tmp_path / "d", '[features]\nocr_languages = ["eng", "deu"]\n')
    languages = read_profile(_env(data)).ocr_languages()

    assert languages == ("eng", "deu")
    for invocations, digest in TODAYS_RECIPE_DIGESTS.items():
        recipe = ingest_recipe(languages, invocations)
        assert recipe["ocrmypdf"]["languages"] == "eng+deu"
        assert recipe["docling"]["ocr_languages"] == ["eng", "deu"]
        assert recipe_config_digest(recipe) == digest
    other = ingest_recipe(("deu",), ())
    assert recipe_config_digest(other) != TODAYS_RECIPE_DIGESTS[()]


def _capture(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> dict:
    seen: dict[str, Any] = {}

    def record(*args: Any, **kwargs: Any) -> Any:
        seen.update(kwargs, args=args)
        return {}

    monkeypatch.setattr(module, name, record)
    return seen


def test_out_flag_beats_the_profile_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invented_profile: Path
) -> None:
    seen = _capture(monkeypatch, cli, "ingest_one")

    assert main(["one", "paper.pdf", "--out", str(tmp_path / "flag")]) == 0
    assert seen["args"][1] == tmp_path / "flag"
    assert seen["ocr_languages"] == ("eng",)

    assert main(["one", "paper.pdf"]) == 0
    assert seen["args"][1] == invented_profile / "library/stores/invented-store"

    seen = _capture(monkeypatch, batch, "run_batch")
    assert main(["batch", "papers.tsv", "--workers", "1"]) == 0
    assert seen["args"][1] == invented_profile / "library/stores/invented-store"
    assert seen["ocr_languages"] == ("eng",)


def test_without_a_profile_out_is_required_and_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("BELEGWERK_DATA", str(tmp_path / "none"))
    seen = _capture(monkeypatch, cli, "ingest_one")

    assert main(["one", "paper.pdf"]) == 2
    assert "library.store" in capsys.readouterr().err
    assert main(["one", "paper.pdf", "--out", str(tmp_path / "s")]) == 2
    assert "features.ocr_languages" in capsys.readouterr().err
    assert seen == {}


def test_sandwich_archive_flag_beats_the_profile_and_one_is_required(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invented_profile: Path, capsys
) -> None:
    def staged(*_args: Any, **kwargs: Any) -> grobid.StageResult:
        seen.update(kwargs)
        return grobid.StageResult(tmp_path, 0, 0, 0.0)

    seen: dict[str, Any] = {}
    monkeypatch.setattr(grobid, "stage_batch", staged)
    stage = ["grobid", "stage", "store", "--all-missing", "--batch-id", "b"]

    assert main([*stage, "--sandwich-archive", str(tmp_path / "flag")]) == 0
    assert seen["sandwich_archive"] == tmp_path / "flag"
    assert seen["lrz"] == INVENTED_LRZ

    assert main(stage) == 0
    assert seen["sandwich_archive"] == invented_profile / "archive"

    lines = INVENTED_PROFILE.replace('sandwich_archive = "archive"', "")
    monkeypatch.setenv("BELEGWERK_DATA", str(write_profile(tmp_path / "d", lines)))
    assert main(stage) == 2
    assert "grobid.lrz.sandwich_archive" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command",
    [
        ["check", "batch"],
        ["errand", "batch", "--operator-confirm"],
        ["finish", "batch", "store"],
        ["repair-coords", "store"],
    ],
)
def test_every_grobid_command_refuses_while_grobid_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, command: list[str]
) -> None:
    data = write_profile(tmp_path / "d", '[features]\ngrobid = "off"\n')
    monkeypatch.setenv("BELEGWERK_DATA", str(data))

    assert main(["grobid", *command]) == 2
    assert "GROBID is off (bw-ingest grobid" in capsys.readouterr().err
