"""Git blob SHA-1 computation and temporary-repo verification helpers."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

_SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")


class GitHashVerificationError(RuntimeError):
    """Raised when git verification fails or disagrees with computed SHA-1."""


def git_blob_sha1(content: str) -> str:
    """Compute the 40-character Git blob SHA-1 hash for UTF-8 content.

    Does NOT add a trailing newline. Matches `git hash-object` on exact bytes.
    """
    data = content.encode("utf-8")
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def verify_blob_hash_with_git(content: str, filename: str = "awake.txt") -> str | None:
    """Verify the blob hash inside a temporary Git repository.

    Returns the 40-character hash printed by `git hash-object`, or None if `git`
    is not installed on PATH.
    """
    git_bin = shutil.which("git")
    if git_bin is None:
        return None

    data = content.encode("utf-8")
    with tempfile.TemporaryDirectory(prefix="tds-git-verify-") as tmpdir:
        tmp_path = Path(tmpdir)
        init_proc = subprocess.run(
            [git_bin, "init", "-q"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if init_proc.returncode != 0:
            raise GitHashVerificationError(
                f"git init failed (exit {init_proc.returncode}): {init_proc.stderr.strip()}"
            )

        target_file = tmp_path / filename
        # Write exact raw UTF-8 bytes with no trailing newline or CRLF conversion.
        target_file.write_bytes(data)

        hash_proc = subprocess.run(
            [git_bin, "-c", "core.autocrlf=false", "hash-object", filename],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if hash_proc.returncode != 0:
            raise GitHashVerificationError(
                f"git hash-object failed (exit {hash_proc.returncode}): {hash_proc.stderr.strip()}"
            )

        git_hash = hash_proc.stdout.strip().lower()
        if not _SHA1_HEX_RE.match(git_hash):
            raise GitHashVerificationError(
                f"Unexpected git hash-object output: {git_hash!r}"
            )
        return git_hash


def compute_and_verify_git_blob_hash(
    content: str,
    filename: str = "awake.txt",
    verify_with_git: bool = True,
    require_git: bool = False,
) -> tuple[str, bool]:
    """Compute exact Git blob SHA-1 and optionally cross-check with `git`.

    Returns `(hex_hash, git_verified)`.
    """
    computed = git_blob_sha1(content)
    if not verify_with_git:
        return computed, False

    git_hash = verify_blob_hash_with_git(content, filename=filename)
    if git_hash is None:
        if require_git:
            raise GitHashVerificationError(
                "Git verification is required, but `git` executable was not found."
            )
        return computed, False

    if git_hash != computed:
        raise GitHashVerificationError(
            f"Hash mismatch between Python ({computed}) and git ({git_hash})."
        )
    return computed, True
