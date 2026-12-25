import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "publish-public.sh"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> None:
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "user.email", "test@example.com")


def test_publish_public_excludes_last_line_without_newline_and_scans_binaries(tmp_path: Path):
    src = tmp_path / "src"
    bare = tmp_path / "public.git"
    src.mkdir()
    bare.mkdir()
    _init_repo(src)
    _git(bare, "init", "-q", "--bare", "-b", "main")

    # No trailing newline on the last line of .public-exclude.
    (src / ".public-exclude").write_bytes(b".public-exclude\nsecret_dir\nlast_excluded.txt")
    (src / "secret_dir").mkdir()
    (src / "secret_dir" / "a.txt").write_text("hidden\n")
    (src / "last_excluded.txt").write_text("also hidden\n")
    (src / "public.txt").write_text("hello world\n")

    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "initial")

    env = {**os.environ, "PUBLIC_REMOTE": str(bare)}
    run = subprocess.run(["bash", str(SCRIPT), "--push"], cwd=src, env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr

    exported_files = set(_git(bare, "ls-tree", "-r", "--name-only", "main").splitlines())
    assert "public.txt" in exported_files
    assert "secret_dir/a.txt" not in exported_files
    assert "last_excluded.txt" not in exported_files
    assert ".public-exclude" not in exported_files

    # A private term in a binary file (with NUL bytes) must abort publishing.
    (src / "blob.bin").write_bytes(b"\x00\x01\x02" + b"local" + b"byte" + b"\x00\x03")
    _git(src, "add", "blob.bin")
    _git(src, "commit", "-qm", "add binary with private term")

    aborted = subprocess.run(["bash", str(SCRIPT), "--push"], cwd=src, env=env, capture_output=True, text=True)
    assert aborted.returncode != 0
    assert "Private terms found" in aborted.stderr


def test_publish_public_fails_on_invalid_private_term(tmp_path: Path):
    src = tmp_path / "src"
    bare = tmp_path / "public.git"
    src.mkdir()
    bare.mkdir()
    _init_repo(src)
    _git(bare, "init", "-q", "--bare", "-b", "main")

    (src / ".public-exclude").write_text(".public-exclude\n")
    (src / "public.txt").write_text("hello world\n")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "initial")
    (src / ".public-terms").write_text("(\n")

    env = {**os.environ, "PUBLIC_REMOTE": str(bare)}
    result = subprocess.run(["bash", str(SCRIPT)], cwd=src, env=env, capture_output=True, text=True)

    assert result.returncode == 1
    assert "Private term scan failed (grep exit 2)" in result.stderr


@pytest.mark.parametrize("match", ["file", "directory", "symlink", "none"])
def test_publish_public_scans_relative_paths_and_symlink_targets(tmp_path, match):
    src = tmp_path / "src"
    bare = tmp_path / "public.git"
    export_tmp = tmp_path / "Fixture-Marker"
    src.mkdir()
    export_tmp.mkdir()
    _init_repo(src)
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    (src / ".public-exclude").write_text(".public-exclude\n")
    (src / "public.txt").write_text("Example\n")
    if match == "file":
        (src / "Fixture-Marker").write_text("Example\n")
    elif match == "directory":
        (src / "Fixture-Marker").mkdir()
        (src / "Fixture-Marker" / "note").write_text("Example\n")
    elif match == "symlink":
        (src / "link").symlink_to("missing/Fixture-Marker")
    _git(src, "add", "-A")
    _git(src, "commit", "-qm", "Export fixture")
    (src / ".public-terms").write_text("fixture-marker\n")

    env = {**os.environ, "PUBLIC_REMOTE": str(bare), "TMPDIR": str(export_tmp)}
    result = subprocess.run(["bash", str(SCRIPT)], cwd=src, env=env, capture_output=True, text=True)
    if match == "none":
        assert result.returncode == 0, result.stderr
        assert "Dry run" in result.stdout
    else:
        assert result.returncode == 1, result.stderr
        assert "Private terms found" in result.stderr
    assert _git(src, "ls-remote", str(bare)) == ""
