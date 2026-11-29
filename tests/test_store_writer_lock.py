import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from belegwerk_pdf2multiview.cli import main
from belegwerk_pdf2multiview.writer import store_writer_lock


def _manifest(path: Path) -> Path:
    path.write_text(
        "pdf_path\titem_key\tattachment_key\nmissing.pdf\tITEM\tATT\n",
        encoding="utf-8",
    )
    return path


def test_second_batch_run_refuses_a_live_writer(tmp_path: Path, capsys) -> None:
    store = tmp_path / "store"
    manifest = _manifest(tmp_path / "papers.tsv")

    with store_writer_lock(store, command="first fixture batch"):
        metadata = json.loads((store / ".writer.lock").read_text(encoding="utf-8"))
        assert metadata["pid"] == os.getpid()
        assert metadata["command"] == "first fixture batch"
        assert (
            main(["batch", str(manifest), "--out", str(store), "--workers", "1"]) == 3
        )

    assert not (store / ".writer.lock").exists()
    assert (
        f"store busy: pid {os.getpid()} since {metadata['started_at']}"
        in capsys.readouterr().err
    )


def test_stale_lock_refuses_without_clearing_it(tmp_path: Path, capsys) -> None:
    store = tmp_path / "store"
    store.mkdir()
    lock = store / ".writer.lock"
    lock.write_text(
        json.dumps(
            {"pid": -1, "started_at": "2020-01-23T00:00:00+00:00", "command": "old"}
        ),
        encoding="utf-8",
    )

    assert (
        main(
            [
                "batch",
                str(_manifest(tmp_path / "papers.tsv")),
                "--out",
                str(store),
                "--workers",
                "1",
            ]
        )
        == 4
    )

    assert lock.exists()
    assert (
        f"stale lock: remove {lock.resolve()} after checking" in capsys.readouterr().err
    )


def test_sigterm_removes_writer_lock(tmp_path: Path) -> None:
    store = tmp_path / "store"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; import time; "
            "from belegwerk_pdf2multiview.writer import store_writer_lock; "
            "lock = store_writer_lock(Path(sys.argv[1])); "
            "lock.__enter__(); time.sleep(60)",
            str(store),
        ]
    )
    lock = store / ".writer.lock"
    try:
        deadline = time.monotonic() + 5
        while not lock.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lock.exists()
        child.send_signal(signal.SIGTERM)
        assert child.wait(timeout=5) == -signal.SIGTERM
        assert not lock.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)
