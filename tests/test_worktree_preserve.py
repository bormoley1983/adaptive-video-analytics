import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "worktree_preserve.py"


def command(*args, cwd):
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=True)


def repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    command("git", "init", "-b", "develop", cwd=repo)
    command("git", "config", "user.email", "test@example.invalid", cwd=repo)
    command("git", "config", "user.name", "Test", cwd=repo)
    (repo / "tracked").write_text("base\n")
    (repo / ".gitignore").write_text("ignored\n")
    command("git", "add", ".", cwd=repo)
    command("git", "commit", "-m", "base", cwd=repo)
    return repo


def test_snapshot_recovers_untracked_and_both_tracked_diffs(tmp_path):
    repo = repository(tmp_path)
    (repo / "tracked").write_text("staged\n")
    command("git", "add", "tracked", cwd=repo)
    (repo / "tracked").write_text("unstaged\n")
    (repo / "odd\nname").write_text("local")
    (repo / "ignored").write_text("ignored")
    dest = tmp_path / "snapshot"

    command(sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest), cwd=repo)

    manifest = json.loads((dest / "manifest.json").read_text())
    assert manifest["complete"]
    assert manifest["ignored_excluded"] == ["ignored"]
    restored = tmp_path / "restored"
    command("git", "clone", str(repo), str(restored), cwd=tmp_path)
    command("git", "apply", "--index", str(dest / "staged.patch"), cwd=restored)
    command("git", "apply", str(dest / "unstaged.patch"), cwd=restored)
    assert (restored / "tracked").read_text() == "unstaged\n"
    assert (dest / "untracked" / "odd\nname").read_text() == "local"


def test_sensitive_untracked_file_is_excluded_and_snapshot_incomplete(tmp_path):
    repo = repository(tmp_path)
    (repo / "secret.txt").write_text("private")
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    assert result.returncode == 1
    assert (
        json.loads((dest / "manifest.json").read_text())["files"][0]["status"]
        == "excluded_sensitive"
    )
    assert not (dest / "untracked" / "secret.txt").exists()


def test_snapshot_refuses_existing_or_nested_destination(tmp_path):
    repo = repository(tmp_path)
    for dest in (tmp_path, repo / "snapshot"):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
            capture_output=True,
            check=False,
        )
        assert result.returncode == 1


def test_inventory_reports_registered_worktree(tmp_path):
    repo = repository(tmp_path)

    result = command(sys.executable, str(SCRIPT), "--repo", str(repo), "inventory", cwd=repo)

    data = json.loads(result.stdout)
    assert data["worktrees"][0]["worktree"] == str(repo)
    assert data["worktrees"][0]["branch"] == "refs/heads/develop"


def test_snapshot_reports_merge_conflict_as_incomplete(tmp_path):
    repo = repository(tmp_path)
    command("git", "checkout", "-b", "other", cwd=repo)
    (repo / "tracked").write_text("other\n")
    command("git", "commit", "-am", "other", cwd=repo)
    command("git", "checkout", "develop", cwd=repo)
    (repo / "tracked").write_text("develop\n")
    command("git", "commit", "-am", "develop", cwd=repo)
    merge = subprocess.run(["git", "merge", "other"], cwd=repo, capture_output=True, check=False)
    assert merge.returncode != 0
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["unmerged_paths"] == ["tracked"]
    assert not manifest["complete"]


def test_snapshot_excludes_untracked_symlink(tmp_path):
    repo = repository(tmp_path)
    (repo / "link").symlink_to("tracked")
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["files"][0]["status"] == "excluded_non_regular"
    assert not (dest / "untracked" / "link").exists()


def test_snapshot_marks_submodule_incomplete(tmp_path):
    repo = repository(tmp_path)
    head = command("git", "rev-parse", "HEAD", cwd=repo).stdout.strip()
    command("git", "update-index", "--add", "--cacheinfo", f"160000,{head},nested", cwd=repo)
    command("git", "commit", "-m", "add gitlink", cwd=repo)
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["submodules"] == ["nested"]
    assert not manifest["complete"]


def test_snapshot_rejects_subdirectory_source(tmp_path):
    repo = repository(tmp_path)
    child = repo / "child"
    child.mkdir()
    (child / "untracked").write_text("data")
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(child), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    assert result.returncode == 1
    assert not dest.exists()


def test_snapshot_detects_untracked_file_changed_after_copy(tmp_path, monkeypatch):
    import importlib.util

    repo = repository(tmp_path)
    (repo / "untracked").write_text("first")
    spec = importlib.util.spec_from_file_location("preserve_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real_git = module.git
    status_calls = 0

    def mutate_after_copy(root, *args):
        nonlocal status_calls
        if args[0] == "status":
            status_calls += 1
            if status_calls == 2:
                (repo / "untracked").write_text("second")
        return real_git(root, *args)

    monkeypatch.setattr(module, "git", mutate_after_copy)
    manifest = module.snapshot(repo, tmp_path / "snapshot")

    assert manifest["files"][0]["status"] == "changed_after_capture"
    assert not manifest["complete"]


def test_snapshot_records_unreadable_file(tmp_path, monkeypatch):
    import importlib.util

    repo = repository(tmp_path)
    source = repo / "untracked"
    source.write_text("data")
    spec = importlib.util.spec_from_file_location("preserve_failure_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    original = module.read_bounded

    def fail_read(path):
        if path == source:
            raise PermissionError("test access denied")
        return original(path)

    monkeypatch.setattr(module, "read_bounded", fail_read)
    manifest = module.snapshot(repo, tmp_path / "snapshot")

    assert manifest["files"][0]["status"] == "inaccessible"
    assert not manifest["complete"]


def test_snapshot_detects_head_change(tmp_path, monkeypatch):
    import importlib.util

    repo = repository(tmp_path)
    spec = importlib.util.spec_from_file_location("preserve_head_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real_git = module.git
    head_calls = 0

    def change_head(root, *args):
        nonlocal head_calls
        if args == ("rev-parse", "HEAD"):
            head_calls += 1
            if head_calls == 2:
                return b"0" * 40 + b"\n"
        return real_git(root, *args)

    monkeypatch.setattr(module, "git", change_head)
    manifest = module.snapshot(repo, tmp_path / "snapshot")

    assert not manifest["head_unchanged"]
    assert not manifest["complete"]


def test_snapshot_preserves_private_readability_and_original_mode(tmp_path):
    repo = repository(tmp_path)
    source = repo / "untracked"
    source.write_text("data")
    source.chmod(0o400)
    dest = tmp_path / "snapshot"

    command(sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest), cwd=repo)

    entry = json.loads((dest / "manifest.json").read_text())["files"][0]
    assert entry["mode"] == "0o400"
    assert (dest / "untracked" / "untracked").stat().st_mode & 0o777 == 0o600
    assert (dest / "untracked" / "untracked").read_text() == "data"


def test_snapshot_marks_intent_to_add_incomplete(tmp_path):
    repo = repository(tmp_path)
    (repo / "planned").write_text("not yet staged\n")
    command("git", "add", "--intent-to-add", "planned", cwd=repo)
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["intent_to_add"] == ["planned"]
    assert not manifest["complete"]


def test_snapshot_reports_assume_unchanged_index_entry(tmp_path):
    repo = repository(tmp_path)
    command("git", "update-index", "--assume-unchanged", "tracked", cwd=repo)
    (repo / "tracked").write_text("hidden change\n")
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["special_index_entries"] == ["h tracked"]
    assert not manifest["complete"]


def test_snapshot_recovers_binary_staged_rename(tmp_path):
    repo = repository(tmp_path)
    (repo / "binary").write_bytes(b"\0original\xff")
    command("git", "add", "binary", cwd=repo)
    command("git", "commit", "-m", "binary", cwd=repo)
    command("git", "mv", "binary", "renamed", cwd=repo)
    (repo / "renamed").write_bytes(b"\0updated\xff")
    dest = tmp_path / "snapshot"

    command(sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest), cwd=repo)

    restored = tmp_path / "restored"
    command("git", "clone", str(repo), str(restored), cwd=tmp_path)
    command("git", "apply", "--index", str(dest / "staged.patch"), cwd=restored)
    command("git", "apply", str(dest / "unstaged.patch"), cwd=restored)
    assert not (restored / "binary").exists()
    assert (restored / "renamed").read_bytes() == b"\0updated\xff"


def test_snapshot_reports_skip_worktree_index_entry(tmp_path):
    repo = repository(tmp_path)
    command("git", "update-index", "--skip-worktree", "tracked", cwd=repo)
    (repo / "tracked").write_text("hidden change\n")
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["special_index_entries"] == ["S tracked"]
    assert not manifest["complete"]


def test_snapshot_excludes_large_file_without_reading_it(tmp_path):
    repo = repository(tmp_path)
    source = repo / "large.dat"
    with source.open("wb") as stream:
        stream.truncate(64 * 1024 * 1024 + 1)
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["files"][0]["status"] == "excluded_large"
    assert not (dest / "untracked" / "large.dat").exists()


def test_snapshot_excludes_common_private_key_name(tmp_path):
    repo = repository(tmp_path)
    (repo / "id_ed25519").write_text("private")
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["files"][0]["status"] == "excluded_sensitive"
    assert not (dest / "untracked" / "id_ed25519").exists()


def test_snapshot_excludes_unignored_cache(tmp_path):
    repo = repository(tmp_path)
    cache = repo / ".cache"
    cache.mkdir()
    (cache / "data").write_text("cache")
    dest = tmp_path / "snapshot"

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo), "snapshot", str(dest)],
        capture_output=True,
        check=False,
    )

    manifest = json.loads((dest / "manifest.json").read_text())
    assert result.returncode == 1
    assert manifest["files"][0]["status"] == "excluded_cache"
    assert not (dest / "untracked" / ".cache" / "data").exists()


def test_snapshot_detects_untracked_mode_change_after_copy(tmp_path, monkeypatch):
    import importlib.util

    repo = repository(tmp_path)
    source = repo / "untracked"
    source.write_text("data")
    source.chmod(0o600)
    spec = importlib.util.spec_from_file_location("preserve_mode_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real_git = module.git
    status_calls = 0

    def change_mode_after_copy(root, *args):
        nonlocal status_calls
        if args[0] == "status":
            status_calls += 1
            if status_calls == 2:
                source.chmod(0o700)
        return real_git(root, *args)

    monkeypatch.setattr(module, "git", change_mode_after_copy)
    manifest = module.snapshot(repo, tmp_path / "snapshot")

    assert manifest["files"][0]["status"] == "changed_after_capture"
    assert not manifest["complete"]
