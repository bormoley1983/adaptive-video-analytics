#!/usr/bin/env python3
"""Inventory Git worktrees and preserve a reviewable, private snapshot."""

import argparse
import datetime as dt
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

MAX_UNTRACKED_BYTES = 64 * 1024 * 1024


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    ).stdout


def paths(data):
    return [os.fsdecode(part) for part in data.split(b"\0") if part]


def inventory(root):
    records = []
    for block in git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0"):
        fields = [os.fsdecode(x) for x in block.split(b"\0") if x]
        if not fields:
            continue
        record = dict(field.split(" ", 1) if " " in field else (field, True) for field in fields)
        worktree = Path(record["worktree"])
        if not record.get("bare") and not record.get("prunable"):
            try:
                record["status"] = paths(
                    git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all")
                )
                record["ignored"] = paths(
                    git(
                        worktree,
                        "ls-files",
                        "--others",
                        "--ignored",
                        "--exclude-standard",
                        "--directory",
                        "-z",
                    )
                )
            except (OSError, subprocess.CalledProcessError) as exc:
                record["error"] = str(exc)
        records.append(record)
    return {
        "captured_utc": dt.datetime.now(dt.UTC).isoformat(),
        "worktrees": records,
        "unmerged_branches": git(
            root, "branch", "--format=%(refname:short)", "--no-merged", "develop"
        )
        .decode()
        .splitlines(),
    }


def sensitive(path):
    return any(
        part.lower()
        in {
            ".env",
            ".ssh",
            ".aws",
            ".codex",
            ".agents",
            "id_rsa",
            "id_ed25519",
            "id_ecdsa",
            "id_dsa",
        }
        or part.lower().startswith(".env.")
        or "credential" in part.lower()
        or "secret" in part.lower()
        or "password" in part.lower()
        or "token" in part.lower()
        or part.lower().endswith((".pem", ".key", ".p12", ".pfx"))
        for part in Path(path).parts
    )


def read_bounded(path):
    with path.open("rb") as stream:
        return stream.read(MAX_UNTRACKED_BYTES + 1)


def snapshot(root, destination):
    root = Path(os.path.realpath(root))
    dest = Path(destination).absolute()
    if git(root, "rev-parse", "--show-prefix") != b"\n":
        raise ValueError("snapshot source must be the worktree root")
    if dest.resolve().is_relative_to(root):
        raise ValueError("snapshot destination must be outside the worktree")
    dest.mkdir(mode=0o700, parents=False, exist_ok=False)
    manifest = {
        "source": str(root),
        "captured_utc": dt.datetime.now(dt.UTC).isoformat(),
        "head": git(root, "rev-parse", "HEAD").decode().strip(),
        "files": [],
        "complete": False,
    }
    try:
        before = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        manifest["intent_to_add"] = [
            os.fsdecode(item[3:]) for item in before.split(b"\0") if item.startswith(b" A ")
        ]
        special_index = git(root, "ls-files", "-v", "-z")
        manifest["special_index_entries"] = [
            os.fsdecode(item)
            for item in special_index.split(b"\0")
            if item and (item[:1].islower() or item.startswith(b"S "))
        ]
        manifest["unmerged_paths"] = paths(
            git(root, "diff", "--name-only", "--diff-filter=U", "-z")
        )
        manifest["submodules"] = [
            os.fsdecode(item.split(b"\t", 1)[1])
            for item in git(root, "ls-files", "--stage", "-z").split(b"\0")
            if item.startswith(b"160000 ") and b"\t" in item
        ]
        patch_commands = (
            (
                "staged.patch",
                ("diff", "--no-ext-diff", "--no-textconv", "--cached", "--binary", "--full-index"),
            ),
            (
                "unstaged.patch",
                ("diff", "--no-ext-diff", "--no-textconv", "--binary", "--full-index"),
            ),
        )
        patches = {name: git(root, *args) for name, args in patch_commands}
        manifest["patch_sha256"] = {}
        for name, data in patches.items():
            (dest / name).write_bytes(data)
            manifest["patch_sha256"][name] = hashlib.sha256(data).hexdigest()
        manifest["ignored_excluded"] = paths(
            git(
                root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"
            )
        )
        for name in paths(git(root, "ls-files", "--others", "--exclude-standard", "-z")):
            entry = {"path": name}
            manifest["files"].append(entry)
            source = root / name
            if sensitive(name):
                entry["status"] = "excluded_sensitive"
                continue
            if any(
                part.lower() in {".cache", "node_modules", "__pycache__", ".venv"}
                for part in Path(name).parts
            ):
                entry["status"] = "excluded_cache"
                continue
            try:
                stat = source.lstat()
                if source.is_symlink() or not source.is_file():
                    entry["status"] = "excluded_non_regular"
                    continue
                if stat.st_size > MAX_UNTRACKED_BYTES:
                    entry.update(status="excluded_large", size=stat.st_size)
                    continue
                data = read_bounded(source)
                if len(data) > MAX_UNTRACKED_BYTES:
                    entry.update(status="excluded_large", size=len(data))
                    continue
                after_stat = source.lstat()
                if (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != (
                    after_stat.st_ino,
                    after_stat.st_size,
                    after_stat.st_mtime_ns,
                    after_stat.st_ctime_ns,
                ):
                    entry["status"] = "changed_during_capture"
                    continue
                target = dest / "untracked" / name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                target.write_bytes(data)
                os.chmod(target, 0o600 | (stat.st_mode & 0o100))
                entry.update(
                    status="copied",
                    sha256=hashlib.sha256(data).hexdigest(),
                    mode=oct(stat.st_mode & 0o777),
                )
            except OSError as exc:
                entry.update(status="inaccessible", error=str(exc))
        after = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        manifest["status_before"] = paths(before)
        manifest["status_after"] = paths(after)
        manifest["patches_unchanged"] = all(
            git(root, *args) == patches[name] for name, args in patch_commands
        )
        for entry in manifest["files"]:
            if entry["status"] != "copied":
                continue
            source = root / entry["path"]
            try:
                if (
                    source.is_symlink()
                    or not source.is_file()
                    or oct(source.lstat().st_mode & 0o777) != entry["mode"]
                    or hashlib.sha256(read_bounded(source)).hexdigest() != entry["sha256"]
                ):
                    entry["status"] = "changed_after_capture"
            except OSError as exc:
                entry.update(status="inaccessible_after_capture", error=str(exc))
        manifest["head_unchanged"] = (
            git(root, "rev-parse", "HEAD").decode().strip() == manifest["head"]
        )
        manifest["complete"] = (
            not manifest["intent_to_add"]
            and not manifest["special_index_entries"]
            and git(root, "ls-files", "-v", "-z") == special_index
            and not manifest["unmerged_paths"]
            and not manifest["submodules"]
            and manifest["head_unchanged"]
            and before == after
            and manifest["patches_unchanged"]
            and all(item["status"] == "copied" for item in manifest["files"])
        )
    finally:
        (dest / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=True) + "\n"
        )
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inventory")
    capture = sub.add_parser("snapshot")
    capture.add_argument("destination", help="new private directory outside the worktree")
    args = parser.parse_args()
    try:
        result = (
            inventory(args.repo)
            if args.command == "inventory"
            else snapshot(args.repo, args.destination)
        )
        print(json.dumps(result, indent=2, ensure_ascii=True))
        return 0 if args.command == "inventory" or result["complete"] else 1
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"preservation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
