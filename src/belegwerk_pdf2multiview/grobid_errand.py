"""Operator-gated, resumable transport of one staged GROBID batch."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .grobid import check_batch
from .profile import LrzGrobid
from .writer import sha256_file

_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
_SAFE_ROOT = re.compile(r"^/[A-Za-z0-9._/-]+$")
_STATES = ["prepared", "locally_checked", "submitted", "remote_job_known", "completed_remotely", "fetched", "digests_verified"]  # fmt: skip  # noqa: E501
_SSH_OPTIONS = ("-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4")
# A dropped link must cost the time already spent uploading, not the errand.
_TRANSPORT_ATTEMPTS = 6
_TRANSPORT_BACKOFF_SECONDS = 15
_MKDIR = 'set -euo pipefail\nmkdir -p "$1/input" "$1/output" "$1/logs"\n'
_VERIFY_INPUTS = 'set -euo pipefail\ncd "$1"\nsha256sum -c input_checksums.sha256\n'
_SUBMIT = r"""set -euo pipefail
cd "$1"
if [ -s submission.job_id ]; then cat submission.job_id
elif ! mkdir submission.lock 2>/dev/null; then
  echo "ambiguous prior submission" >&2; exit 75
else
  job_id="$(sbatch --parsable grobid_fulltext.slurm)"
  printf "%s\n" "$job_id" > .submission.job_id.tmp; mv .submission.job_id.tmp submission.job_id
  rmdir submission.lock; printf "%s\n" "$job_id"
fi
"""  # noqa: E501
_OUTPUT_DIGESTS = 'set -euo pipefail\ncd "$1"\nfind output -type f -name "*.tei.xml" -exec sha256sum {} + | sort\n'  # noqa: E501
CommandRunner = Callable[..., str]


class ErrandError(RuntimeError):
    """A transport failure that requires operator attention."""


def _read_context(batch_dir: Path, lrz: LrzGrobid) -> dict[str, Any]:
    """Run the complete offline check before returning any network arguments."""
    try:
        checked = check_batch(batch_dir.expanduser().resolve(), lrz)
    except (KeyError, OSError, ValueError) as exc:
        raise ErrandError(f"local batch check failed: {exc}") from exc
    root, endpoint = checked.remote_batch_dir, checked.remote
    if not _SAFE_ROOT.fullmatch(root) or root == "/" or ".." in Path(root).parts:
        raise ErrandError("unsafe remote root")
    if not all(_SAFE_NAME.fullmatch(part) for part in endpoint.split("@")):
        raise ErrandError("unsafe remote endpoint")
    expected = {item.expected_tei_name for item in checked.staged_pdfs}
    if len(expected) != checked.input_count or not all(
        _SAFE_NAME.fullmatch(name) for name in expected
    ):
        raise ErrandError("unsafe or duplicate expected TEI names")
    checksums = checked.batch_dir / "input_checksums.sha256"
    return {
        "dir": checked.batch_dir,
        "batch_id": checked.batch_id,
        "input_digest": checked.input_manifest_sha256,
        "endpoint": endpoint,
        "root": root,
        "expected": expected,
        "legacy_checksums": None
        if checksums.exists()
        else "".join(
            f"{item.source_sha256}  "
            f"{item.path.relative_to(checked.batch_dir).as_posix()}\n"
            for item in checked.staged_pdfs
        ),
    }


def _default_runner(command: list[str], *, input_text: str | None = None) -> str:
    try:
        result = subprocess.run(
            command, input=input_text, text=True, check=True, capture_output=True
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise ErrandError(f"command failed ({command[0]}): {detail or exc}") from exc
    return result.stdout.strip()


def _save(path: Path, receipt: dict[str, Any]) -> None:
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def _receipt(context: dict[str, Any]) -> dict[str, Any]:
    path = context["dir"] / "errand_receipt.json"
    if path.exists():
        receipt = json.loads(path.read_text(encoding="utf-8"))
    else:
        receipt = {
            "batch_id": context["batch_id"],
            "input_manifest_sha256": context["input_digest"],
            "state": "prepared",
        }
        _save(path, receipt)
    if (
        receipt.get("batch_id") != context["batch_id"]
        or receipt.get("input_manifest_sha256") != context["input_digest"]
        or receipt.get("state") not in _STATES
    ):
        raise ErrandError("errand receipt is invalid or belongs to different bytes")
    return receipt


def _advance(
    context: dict[str, Any], receipt: dict[str, Any], state: str, **updates: Any
) -> dict[str, Any]:
    if _STATES.index(state) != _STATES.index(receipt["state"]) + 1:
        raise ErrandError(f"invalid receipt transition: {receipt['state']} -> {state}")
    value = {**receipt, **updates, "state": state}
    _save(context["dir"] / "errand_receipt.json", value)
    return value


def _ssh(context: dict[str, Any], run: CommandRunner, script: str) -> str:
    command = ["ssh", *_SSH_OPTIONS, context["endpoint"], f"bash -s -- {shlex.quote(context['root'])}"]  # fmt: skip  # noqa: E501
    return run(command, input_text=script)


def _rsync(
    run: CommandRunner,
    source: str,
    target: str,
    *,
    attempts: int = _TRANSPORT_ATTEMPTS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Push one remote path and resume interrupted transfers."""
    command = ["rsync", "-a", "--partial-dir=.rsync-partial", "--timeout=180", "-e", " ".join(("ssh", *_SSH_OPTIONS)), source, target]  # fmt: skip  # noqa: E501
    for attempt in range(1, attempts + 1):
        try:
            run(command)
            return
        except ErrandError as exc:
            if attempt == attempts:
                raise
            delay = _TRANSPORT_BACKOFF_SECONDS * 2 ** (attempt - 1)
            print(
                f"rsync attempt {attempt}/{attempts} failed ({exc}); "
                f"resuming in {delay}s",
                flush=True,
            )
            sleep(delay)


def _parse_digests(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})\s+output/(.+)", line.strip())
        name = Path(match.group(2)).name if match else ""
        if match is None or not _SAFE_NAME.fullmatch(name) or name in values:
            raise ErrandError(f"invalid remote output checksum line: {line!r}")
        values[name] = match.group(1)
    return values


def run_errand(
    batch_dir: Path,
    *,
    lrz: LrzGrobid,
    operator_confirm: bool,
    accept_partial: bool = False,
    runner: CommandRunner | None = None,
) -> int:
    """Run or resume the networked stage; return 3 while Slurm is active.

    Require operator confirmation. Use the operator's existing SSH authentication;
    a live ControlMaster session can avoid a new credential prompt."""

    if not operator_confirm:
        raise ErrandError(
            "errand requires --operator-confirm; run it yourself unless a live "
            "ControlMaster session already carries the authentication"
        )
    context = _read_context(batch_dir, lrz)
    run = runner or _default_runner
    receipt = _receipt(context)
    if receipt["state"] == "prepared":
        receipt = _advance(context, receipt, "locally_checked", contacted_service=False)
    if receipt["state"] == "digests_verified":
        return 0
    endpoint, root = context["endpoint"], context["root"]
    if receipt["state"] == "locally_checked":
        if context["legacy_checksums"] is not None:
            checksums = context["dir"] / "input_checksums.sha256"
            temporary = checksums.with_suffix(".sha256.tmp")
            temporary.write_text(context["legacy_checksums"], encoding="utf-8")
            temporary.replace(checksums)
        _ssh(context, run, _MKDIR)
        _rsync(run, f"{context['dir'] / 'input'}/", f"{endpoint}:{root}/input/")
        for name in (
            "batch_manifest.json",
            "input_manifest.jsonl",
            "input_checksums.sha256",
            "grobid_fulltext.slurm",
        ):
            _rsync(run, str(context["dir"] / name), f"{endpoint}:{root}/")
        _ssh(context, run, _VERIFY_INPUTS)
        receipt = _advance(context, receipt, "submitted")
    if receipt["state"] == "submitted":
        job_id = _ssh(context, run, _SUBMIT).split(";", 1)[0]
        if not re.fullmatch(r"[0-9_]+", job_id):
            raise ErrandError(f"LRZ returned invalid Slurm job id: {job_id!r}")
        receipt = _advance(context, receipt, "remote_job_known", job_id=job_id)
    if receipt["state"] == "remote_job_known":
        job_id = receipt["job_id"]
        active = _ssh(context, run, f"set -euo pipefail\nsqueue --clusters={lrz.clusters} -h -j {job_id} -o %T || true\n")  # fmt: skip  # noqa: E501
        if active:
            return 3
        state_rows = _ssh(context, run, f"set -euo pipefail\nsacct --clusters={lrz.clusters} -n -X -j {job_id} -o State\n").splitlines()  # fmt: skip  # noqa: E501
        state = state_rows[0].strip() if state_rows else "unknown"
        if not state.startswith("COMPLETED"):
            raise ErrandError(f"Slurm job {job_id} ended in {state}")
        receipt = _advance(context, receipt, "completed_remotely", slurm_state=state)
    if receipt["state"] == "completed_remotely":
        remote_digests = _parse_digests(_ssh(context, run, _OUTPUT_DIGESTS))
        missing = sorted(context["expected"] - set(remote_digests))
        unexpected = sorted(set(remote_digests) - context["expected"])
        if unexpected:
            # Names nobody submitted: the remote directory is not what we think it is.
            raise ErrandError(
                f"remote output holds {len(unexpected)} file(s) that were never "
                f"submitted, first {unexpected[0]!r}"
            )
        if missing:
            # A shortfall used to fail with no names, which told the operator nothing
            # and withheld every document that did succeed. Record the names either way.
            receipt = {**receipt, "missing_tei": missing}
            _save(context["dir"] / "errand_receipt.json", receipt)
            if not accept_partial:
                raise ErrandError(
                    f"{len(missing)} of {len(context['expected'])} documents "
                    f"produced no TEI; they are listed as missing_tei in "
                    f"errand_receipt.json. Re-run with --accept-partial to fetch "
                    f"the {len(remote_digests)} that succeeded."
                )
        _rsync(run, f"{endpoint}:{root}/output/", f"{context['dir'] / 'output'}/")
        _rsync(run, f"{endpoint}:{root}/logs/", f"{context['dir'] / 'logs'}/")
        receipt = _advance(
            context, receipt, "fetched", remote_tei_sha256=remote_digests
        )
    if receipt["state"] == "fetched":
        local = {
            path.name: sha256_file(path)
            for path in (context["dir"] / "output").rglob("*.tei.xml")
        }
        if local != receipt.get("remote_tei_sha256"):
            raise ErrandError("fetched TEI digests disagree with remote results")
        _advance(context, receipt, "digests_verified", returned_count=len(local))
    return 0
