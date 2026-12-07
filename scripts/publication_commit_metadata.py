"""Verify raw author and committer fields without outputting identity values."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess


LOGIN = r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*(?:\[bot\])?"
NOREPLY = re.compile(rb"(?:[1-9][0-9]*\+)?(" + LOGIN.encode() + rb")@users\.noreply\.github\.com")
OID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def allowed(name: bytes, email: bytes) -> bool:
    match = NOREPLY.fullmatch(email)
    return bool(match and name.lower() == match[1].lower())


def audit(root: Path, ref: str) -> tuple[int, list[tuple[str, str]]]:
    def git(*args: str) -> bytes:
        return subprocess.check_output(
            ["git", "--no-replace-objects", "-C", str(root), *args], stderr=subprocess.DEVNULL,
        )

    if git("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise ValueError("Full history is required")
    target = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()
    if not OID.fullmatch(target):
        raise ValueError("Invalid commit id")
    # Lowercase placeholders read the actual fields, not mailmap aliases.
    raw = git("log", "--no-show-signature", "--encoding=UTF-8", "-z",
              "--format=%H%x00%an%x00%ae%x00%cn%x00%ce", target.decode("ascii"), "--")
    fields = raw.split(b"\0")
    if not raw or len(fields) % 5 != 1 or fields[-1] != b"":
        raise ValueError("Invalid commit metadata")
    findings = []
    for i in range(0, len(fields) - 1, 5):
        sha, aname, aemail, cname, cemail = fields[i:i + 5]
        if not OID.fullmatch(sha):
            raise ValueError("Invalid commit id")
        for field, name, email in (("author", aname, aemail), ("committer", cname, cemail)):
            if not allowed(name, email):
                findings.append((sha.decode("ascii"), field))
    return (len(fields) - 1) // 5, findings


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    args = parser.parse_args()
    try:
        count, findings = audit(args.repo, args.ref)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("Commit metadata: ERROR; cannot verify complete history")
        return 2
    for sha, field in findings:
        print(f"{sha}: unapproved-{field}")
    print(f"Commit metadata: {'FAILED' if findings else 'passed'}; commits={count}; findings={len(findings)}")
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
