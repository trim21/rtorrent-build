"""Shared subprocess wrapper."""

import os
import shlex
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

TAIL_BYTES = 64 * 1024


class CmdError(subprocess.CalledProcessError):
    pass


def default_nproc() -> int:
    """Leave one core free so the build never starves the rest of the machine."""
    raw = os.environ.get("RTORRENT_NPROC") or os.environ.get("RTORRENT_JOBS")
    if raw:
        try:
            return int(raw)
        except ValueError:
            raise SystemExit(f"Invalid job count: {raw!r}") from None
    return max(1, (os.cpu_count() or 1) - 1)


def _log_tail(path: Path, start: int, limit: int = TAIL_BYTES) -> str:
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        end = f.tell()
        f.seek(max(start, end - limit))
        return f.read().decode(errors="replace")


class Commander:
    """Runs shell commands, prints them, and logs full output to a file.

    stdout and stderr go straight to the log file, so nothing is buffered in
    memory; a failed command attaches the tail of its log section to CmdError.
    """

    def __init__(self, log_path: Path, jobs: int | None = None) -> None:
        self.log_path = log_path
        self._jobs = jobs if jobs is not None else default_nproc()

    def nproc_args(self) -> list[str]:
        return ["-j", str(self._jobs)]

    def _log_header(self, f: BinaryIO, cmd_str: str) -> None:
        ts = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")
        f.write(f"{'=' * 70}\nTIME: {ts}\nCMD:  {cmd_str}\n{'-' * 70}\n".encode())

    @staticmethod
    def _log_footer(f: BinaryIO, exit_code: int) -> None:
        f.write(f"\n{'-' * 70}\nEXIT: {exit_code}\n{'=' * 70}\n\n".encode())

    def run(
        self,
        args: Sequence[str | Path],
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        desc: str = "",
    ) -> None:
        cmd_str = shlex.join(str(a) for a in args)
        if desc:
            print(f"$ {cmd_str}  # {desc}")
        else:
            print(f"$ {cmd_str}")

        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "ab") as f:
            self._log_header(f, cmd_str)
            start = f.tell()
            f.flush()
            proc = subprocess.run(
                [str(a) for a in args],
                cwd=str(cwd) if cwd else None,
                env=env,
                stdout=f,
                stderr=subprocess.STDOUT,
            )
            output = _log_tail(self.log_path, start) if proc.returncode != 0 else ""
            self._log_footer(f, proc.returncode)

        if proc.returncode != 0:
            raise CmdError(
                proc.returncode,
                list(args),
                output=output,
                stderr=None,
            )
