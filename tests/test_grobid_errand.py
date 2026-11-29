import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import belegwerk_pdf2multiview.grobid_errand as errand
from belegwerk_pdf2multiview.grobid_errand import ErrandError, _rsync

from .helpers import INVENTED_LRZ


def run_errand(batch_dir: Path, **kwargs: object) -> int:
    return errand.run_errand(batch_dir, lrz=INVENTED_LRZ, **kwargs)


def _sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _batch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, bytes]:
    batch = tmp_path / "batch"
    (batch / "input").mkdir(parents=True)
    pdf = b"synthetic pdf"
    pdf_sha = _sha(pdf)
    (batch / "input" / f"{pdf_sha}.pdf").write_bytes(pdf)
    row = {
        "batch_id": "test-batch",
        "parsed_pdf": {"sha256": pdf_sha},
        "transport": {
            "remote_input_name": f"{pdf_sha}.pdf",
            "expected_tei_name": f"{pdf_sha}.tei.xml",
        },
    }
    input_path = batch / "input_manifest.jsonl"
    input_path.write_text(json.dumps(row, sort_keys=True) + "\n", encoding="utf-8")
    manifest = {
        "batch_id": "test-batch",
        "input_count": 1,
        "input_manifest_sha256": _sha(input_path.read_bytes()),
        "remote": {
            "host": INVENTED_LRZ.host,
            "account": INVENTED_LRZ.account,
            "root": "/remote/test",
        },
    }
    (batch / "batch_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (batch / "grobid_fulltext.slurm").write_text(
        f"#SBATCH --clusters={INVENTED_LRZ.clusters}\n", encoding="utf-8"
    )
    staged = SimpleNamespace(
        expected_tei_name=f"{pdf_sha}.tei.xml",
        source_sha256=pdf_sha,
        path=(batch / "input" / f"{pdf_sha}.pdf").resolve(),
    )
    checked = SimpleNamespace(
        batch_dir=batch.resolve(),
        batch_id="test-batch",
        input_manifest_sha256=manifest["input_manifest_sha256"],
        input_count=1,
        remote=INVENTED_LRZ.endpoint,
        remote_batch_dir="/remote/test",
        staged_pdfs=(staged,),
    )
    monkeypatch.setattr(errand, "check_batch", lambda _batch, _lrz: checked)
    return batch, f"{pdf_sha}.tei.xml".encode()


class _Runner:
    def __init__(
        self,
        batch: Path,
        tei_name: str,
        *,
        active: bool = False,
        corrupt: bool = False,
        shortfall: bool = False,
    ):
        self.batch = batch
        self.tei_name = tei_name
        self.active = active
        self.corrupt = corrupt
        self.shortfall = shortfall
        self.calls: list[tuple[list[str], str | None]] = []
        self.tei = b"<TEI/>"

    def __call__(self, command: list[str], *, input_text: str | None = None) -> str:
        self.calls.append((command, input_text))
        if command[0] == "rsync" and "/output/" in command[-2]:
            (self.batch / "output").mkdir(exist_ok=True)
            if not self.shortfall:  # a remote with no TEI transfers no TEI
                (self.batch / "output" / self.tei_name).write_bytes(
                    b"bad" if self.corrupt else self.tei
                )
        if input_text and "sbatch --parsable" in input_text:
            return "12345"
        if input_text and "squeue --clusters" in input_text:
            return "RUNNING" if self.active else ""
        if input_text and "sacct --clusters" in input_text:
            return "COMPLETED"
        if input_text and "find output -type f" in input_text:
            if self.shortfall:
                return ""
            return f"{_sha(self.tei)}  output/{self.tei_name}"
        return ""


def test_errand_refuses_before_validation_or_commands(tmp_path: Path) -> None:
    calls: list[object] = []
    with pytest.raises(ErrandError, match="operator-confirm"):
        run_errand(
            tmp_path / "absent",
            operator_confirm=False,
            runner=lambda *a, **k: calls.append(a),
        )
    assert calls == []


def test_invalid_local_batch_never_runs_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        errand,
        "check_batch",
        lambda _batch, _lrz: (_ for _ in ()).throw(ValueError("bad")),
    )
    with pytest.raises(ErrandError, match="local batch check failed"):
        run_errand(
            tmp_path, operator_confirm=True, runner=lambda *a, **k: calls.append(a)
        )
    assert calls == []


def test_errand_resumes_without_reupload_or_resubmit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch, encoded_name = _batch(tmp_path, monkeypatch)
    runner = _Runner(batch, encoded_name.decode(), active=True)
    assert run_errand(batch, operator_confirm=True, runner=runner) == 3
    squeue = f"squeue --clusters={INVENTED_LRZ.clusters} -h -j 12345"
    assert any(squeue in (text or "") for _command, text in runner.calls)
    assert (batch / "input_checksums.sha256").read_text() == (
        f"{_sha(b'synthetic pdf')}  input/{_sha(b'synthetic pdf')}.pdf\n"
    )
    assert (
        json.loads((batch / "errand_receipt.json").read_text())["state"]
        == "remote_job_known"
    )

    runner.calls.clear()
    runner.active = False
    assert run_errand(batch, operator_confirm=True, runner=runner) == 0
    assert (
        json.loads((batch / "errand_receipt.json").read_text())["state"]
        == "digests_verified"
    )
    assert not any(
        call[0][0] == "rsync" and "/input/" in call[0][-2] for call in runner.calls
    )
    assert not any(call[1] and "sbatch --parsable" in call[1] for call in runner.calls)


def test_errand_rejects_fetched_digest_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch, encoded_name = _batch(tmp_path, monkeypatch)
    runner = _Runner(batch, encoded_name.decode(), corrupt=True)
    with pytest.raises(ErrandError, match="digests disagree"):
        run_errand(batch, operator_confirm=True, runner=runner)
    assert json.loads((batch / "errand_receipt.json").read_text())["state"] == "fetched"


def test_a_dropped_link_resumes_instead_of_failing_the_errand() -> None:
    """An interrupted upload resumes without losing the entire errand."""
    calls: list[int] = []
    waited: list[float] = []

    def flaky(command: list[str], *, input_text: str | None = None) -> str:
        calls.append(1)
        if len(calls) < 3:
            raise ErrandError("command failed (rsync): write error: Broken pipe (32)")
        return ""

    _rsync(flaky, "source/", "host:target/", sleep=waited.append)

    assert len(calls) == 3
    assert waited == [15, 30]  # backs off rather than hammering a link that just died


def test_a_link_that_never_comes_back_still_fails() -> None:
    def dead(command: list[str], *, input_text: str | None = None) -> str:
        raise ErrandError("command failed (rsync): write error: Broken pipe (32)")

    with pytest.raises(ErrandError, match="Broken pipe"):
        _rsync(dead, "source/", "host:target/", attempts=3, sleep=lambda _: None)


def test_a_shortfall_names_the_documents_and_withholds_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report missing TEI by document name while retaining successful output."""
    batch, encoded_name = _batch(tmp_path, monkeypatch)
    runner = _Runner(batch, encoded_name.decode(), shortfall=True)

    with pytest.raises(ErrandError, match="1 of 1 documents produced no TEI"):
        run_errand(batch, operator_confirm=True, runner=runner)

    receipt = json.loads((batch / "errand_receipt.json").read_text())
    assert receipt["missing_tei"] == [encoded_name.decode()]
    assert receipt["state"] == "completed_remotely"
    assert not any(
        call[0][0] == "rsync" and "/output/" in call[0][-2] for call in runner.calls
    )


def test_accept_partial_fetches_what_succeeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch, encoded_name = _batch(tmp_path, monkeypatch)
    runner = _Runner(batch, encoded_name.decode(), shortfall=True)

    assert (
        run_errand(batch, operator_confirm=True, accept_partial=True, runner=runner)
        == 0
    )

    receipt = json.loads((batch / "errand_receipt.json").read_text())
    assert receipt["state"] == "digests_verified"
    assert receipt["missing_tei"] == [
        encoded_name.decode()
    ]  # the shortfall stays on record
