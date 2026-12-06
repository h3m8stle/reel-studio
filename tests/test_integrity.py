from pathlib import Path

import pytest

from reel.integrity import changed_artifacts, read_copy, restore_text_artifact

SCRIPT = Path("artifacts/write/script.md")


def test_changed_artifacts_compares_snapshots_before_and_after():
    script, scenes, notes, voice = map(Path, ("script.md", "scenes", "notes.md", "voice.wav"))
    before = {script: "a", scenes: "b", voice: "c"}
    after = {script: "a", scenes: "changed", notes: "new"}
    assert changed_artifacts(before, after) == (notes, scenes, voice)
    assert changed_artifacts(before, dict(before)) == ()


@pytest.fixture
def video(tmp_path):
    root = tmp_path / "video"
    (root / "artifacts/write").mkdir(parents=True)
    (root / ".staging/scratch").mkdir(parents=True)
    return root


def original_copy(tmp_path):
    source = tmp_path / "source.md"
    source.write_text("original\n")
    return read_copy(source)


def restore(video, copy):
    restore_text_artifact(video, SCRIPT, copy, video / ".staging/scratch")


def test_restore_replaces_an_edited_file(tmp_path, video):
    (video / SCRIPT).write_text("tampered\n")
    restore(video, original_copy(tmp_path))
    assert (video / SCRIPT).read_text() == "original\n"


def test_restore_recreates_a_deleted_file_and_its_directories(tmp_path, video):
    (video / "artifacts/write").rmdir()
    restore(video, original_copy(tmp_path))
    assert (video / SCRIPT).read_text() == "original\n"


def test_restore_removes_an_artifact_that_did_not_exist(video):
    (video / SCRIPT).write_text("created\n")
    restore(video, None)
    assert not (video / SCRIPT).exists()


def test_restore_replaces_a_directory_put_where_the_file_was(tmp_path, video):
    (video / SCRIPT).mkdir()
    (video / SCRIPT / "inner.md").write_text("tampered\n")
    restore(video, original_copy(tmp_path))
    assert (video / SCRIPT).read_text() == "original\n"


def test_restore_replaces_a_file_where_a_parent_directory_belongs(tmp_path, video):
    (video / "artifacts/write").rmdir()
    (video / "artifacts/write").write_text("not a directory\n")
    restore(video, original_copy(tmp_path))
    assert (video / SCRIPT).read_text() == "original\n"


def test_restore_does_not_write_through_a_symlinked_parent(tmp_path, video):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "script.md").write_text("outside\n")
    (video / "artifacts/write").rmdir()
    (video / "artifacts/write").symlink_to(elsewhere, target_is_directory=True)
    restore(video, original_copy(tmp_path))
    assert not (video / "artifacts/write").is_symlink()
    assert (video / SCRIPT).read_text() == "original\n"
    assert (elsewhere / "script.md").read_text() == "outside\n"


def test_restore_writes_a_directory_copy(tmp_path, video):
    source = tmp_path / "scenes"
    source.mkdir()
    (source / "one.md").write_text("scene one\n")
    target = Path("artifacts/write/scenes")
    (video / target).mkdir()
    (video / target / "one.md").write_text("tampered\n")
    (video / target / "extra.md").write_text("extra\n")
    restore_text_artifact(video, target, read_copy(source), video / ".staging/scratch")
    assert sorted(path.name for path in (video / target).iterdir()) == ["one.md"]
    assert (video / target / "one.md").read_text() == "scene one\n"
