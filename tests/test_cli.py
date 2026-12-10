import hashlib
import json
from pathlib import Path
from shutil import copytree

import pytest
from click.testing import CliRunner

from reel import __version__
from reel.cli import main

DEMO_POSITIONING = Path(__file__).resolve().parents[1] / "examples/demo-positioning.yaml"


def test_version_option_prints_the_package_version():
    result = CliRunner().invoke(main, ["--version"])
    assert result.exit_code == 0
    assert result.output == f"reel, version {__version__}\n"


def test_owner_can_review_and_approve_positioning_before_adding_a_pack(tmp_path, monkeypatch):
    runner = CliRunner()
    channel = tmp_path / "channel"
    initialized = runner.invoke(main, ["init", str(channel)])
    assert initialized.exit_code == 0, initialized.output
    assert not (channel / "packs").exists()
    monkeypatch.chdir(channel)
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 1
    assert "The channel has no packs." in checked.output

    draft = channel / "g1/positioning.yaml"
    assert draft.is_file()
    contents = DEMO_POSITIONING.read_bytes()
    draft.write_bytes(contents)
    revision = hashlib.sha256(contents).hexdigest()

    shown = runner.invoke(main, ["g1", "show"])
    assert shown.exit_code == 0, shown.output
    assert contents.decode() in shown.output
    assert revision in shown.output
    assert "Active revision: none" in shown.output
    approved = runner.invoke(main, ["g1", "approve", revision, "--by", "Channel Owner"])
    assert approved.exit_code == 0, approved.output
    assert (channel / f"g1/revisions/{revision}.yaml").read_bytes() == contents
    record = json.loads((channel / f"g1/approvals/{revision}.json").read_bytes())
    assert record["revision"] == revision
    assert record["approved_by"] == "Channel Owner"
    assert record["approved_at"].endswith("Z")
    assert (channel / "g1/active").read_text() == revision + "\n"
    assert (channel / "channel.yaml").read_text() == "max_retries: 2\n"
    repeated = runner.invoke(main, ["g1", "approve", revision, "--by", "Different Name"])
    assert repeated.exit_code == 0, repeated.output
    assert json.loads((channel / f"g1/approvals/{revision}.json").read_bytes()) == record

    snapshot = channel / f"g1/revisions/{revision}.yaml"
    snapshot.write_text("modified\n")
    damaged = runner.invoke(main, ["g1", "approve", revision, "--by", "Channel Owner"])
    assert damaged.exit_code == 1
    assert "G1 snapshot has been modified" in damaged.output
    assert snapshot.read_text() == "modified\n"


@pytest.fixture
def g1_draft(tmp_path, monkeypatch):
    runner = CliRunner()
    root = tmp_path / "channel"
    initialized = runner.invoke(main, ["init", str(root)])
    assert initialized.exit_code == 0, initialized.output
    monkeypatch.chdir(root)
    draft = root / "g1" / "positioning.yaml"
    contents = DEMO_POSITIONING.read_bytes()
    draft.write_bytes(contents)
    return runner, draft, hashlib.sha256(contents).hexdigest()


@pytest.mark.parametrize(
    ("owner", "error"),
    [
        ("<tên bạn>", "without surrounding angle brackets"),
        ("  <tên bạn>  ", "without surrounding angle brackets"),
        ("<>", "without surrounding angle brackets"),
        ("<   >", "without surrounding angle brackets"),
        ("<<An>>", "without surrounding angle brackets"),
        ("<An> <Bình>", "without surrounding angle brackets"),
        ("", "The approving owner name must not be blank."),
        (" \t ", "The approving owner name must not be blank."),
    ],
)
def test_g1_rejects_placeholder_or_blank_owner_without_writing(g1_draft, owner, error):
    runner, draft, revision = g1_draft

    result = runner.invoke(main, ["g1", "approve", revision, "--by", owner])

    assert result.exit_code == 1, result.output
    assert error in result.output
    for name in ("revisions", "approvals", "active"):
        assert not (draft.parent / name).exists()


@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        ("  Nguyễn An  ", "Nguyễn An"),
        ("An <Biên tập>", "An <Biên tập>"),
        ("<An> Nguyễn", "<An> Nguyễn"),
        ("〈An〉", "〈An〉"),
        ("＜An＞", "＜An＞"),
    ],
)
def test_g1_records_trimmed_owner_without_enclosing_ascii_brackets(g1_draft, owner, expected):
    runner, draft, revision = g1_draft

    result = runner.invoke(main, ["g1", "approve", revision, "--by", owner])

    assert result.exit_code == 0, result.output
    record = json.loads((draft.parent / "approvals" / f"{revision}.json").read_bytes())
    assert record["approved_by"] == expected


def test_g1_rejects_placeholder_on_reactivation_without_changing_legacy_approval(g1_draft):
    runner, draft, first = g1_draft
    g1 = draft.parent
    first_contents = draft.read_bytes()
    approved = runner.invoke(main, ["g1", "approve", first, "--by", "Nguyễn An"])
    assert approved.exit_code == 0, approved.output

    first_approval = g1 / "approvals" / f"{first}.json"
    legacy = json.loads(first_approval.read_bytes())
    legacy["approved_by"] = "<tên bạn>"
    first_approval.write_text(json.dumps(legacy), encoding="utf-8")

    second_contents = first_contents + b"\n# New revision\n"
    draft.write_bytes(second_contents)
    second = hashlib.sha256(second_contents).hexdigest()
    approved = runner.invoke(main, ["g1", "approve", second, "--by", "Nguyễn An"])
    assert approved.exit_code == 0, approved.output

    protected = {
        path: path.read_bytes()
        for revision in (first, second)
        for path in (g1 / "approvals" / f"{revision}.json", g1 / "revisions" / f"{revision}.yaml")
    }
    draft.write_bytes(first_contents)
    rejected = runner.invoke(main, ["g1", "approve", first, "--by", "<tên bạn>"])
    assert rejected.exit_code == 1, rejected.output
    assert "without surrounding angle brackets" in rejected.output
    assert (g1 / "active").read_text() == second + "\n"
    assert {path: path.read_bytes() for path in protected} == protected

    reactivated = runner.invoke(main, ["g1", "approve", first, "--by", "Nguyễn An"])
    assert reactivated.exit_code == 0, reactivated.output
    assert (g1 / "active").read_text() == first + "\n"
    assert {path: path.read_bytes() for path in protected} == protected


@pytest.mark.parametrize("has_g1_directory", [False, True])
def test_g1_points_existing_channels_to_the_draft_template(tmp_path, monkeypatch, has_g1_directory):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "channel.yaml").write_text("max_retries: 2\n")
    if has_g1_directory:
        (tmp_path / "g1").mkdir()

    runner = CliRunner()
    for command in (["g1", "show"], ["g1", "approve", "0" * 64, "--by", "Owner"]):
        result = runner.invoke(main, command)
        assert result.exit_code == 1
        assert "No G1 draft found" in result.output
        assert "g1/positioning.yaml" in result.output


@pytest.mark.parametrize(
    ("original", "replacement", "field"),
    [
        (b"language: English\n", b"", "language"),
        (b"formats: [short]", b"formats: []", "formats"),
        (b"separate_review: []", b"", "separate_review"),
        (b"depends_on_revenue: false", b"depends_on_revenue: true", "monetization"),
        (b"depends_on_revenue: false", b"depends_on_revenue: !!bool perhaps", "depends_on_revenue"),
        (b"language: English", b"language: !!timestamp invalid", "language"),
        (
            b"depends_on_revenue: false",
            b"depends_on_revenue: true\n"
            b"monetization:\n"
            b"  goal: Fund the production of the series.\n"
            b"  official_source: Platform eligibility guide\n"
            b"  checked_on: 2026-02-31\n"
            b"  outstanding_conditions: []",
            "checked_on",
        ),
    ],
)
def test_invalid_g1_cannot_be_reviewed_or_approved(tmp_path, monkeypatch, original, replacement, field):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    initialized = runner.invoke(main, ["init"])
    assert initialized.exit_code == 0, initialized.output
    contents = DEMO_POSITIONING.read_bytes().replace(original, replacement)
    (tmp_path / "g1/positioning.yaml").write_bytes(contents)
    revision = hashlib.sha256(contents).hexdigest()

    for command in (["g1", "show"], ["g1", "approve", revision, "--by", "Owner"]):
        result = runner.invoke(main, command)
        assert result.exit_code == 1
        assert field in result.output
        if b"!!" in replacement:
            assert "line " in result.output
            assert "column " in result.output
    assert not (tmp_path / "g1/approvals").exists()
    assert not (tmp_path / "g1/active").exists()


def test_g1_activation_preserves_a_concurrent_settings_edit(tmp_path, monkeypatch):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    initialized = runner.invoke(main, ["init"])
    assert initialized.exit_code == 0, initialized.output
    settings = tmp_path / "channel.yaml"
    active = tmp_path / "g1/active"
    contents = DEMO_POSITIONING.read_bytes()
    (tmp_path / "g1/positioning.yaml").write_bytes(contents)
    revision = hashlib.sha256(contents).hexdigest()
    edited_settings = "# Saved while G1 was being activated.\nmax_retries: 9\n"
    replace = Path.replace

    def save_settings_before_activation(self, target):
        if target in (settings, active):
            settings.write_text(edited_settings)
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", save_settings_before_activation)

    result = runner.invoke(main, ["g1", "approve", revision, "--by", "Owner"])

    assert result.exit_code == 0, result.output
    assert settings.read_text() == edited_settings
    assert active.read_text() == revision + "\n"


def test_g1_refuses_to_write_approval_records_outside_the_channel(tmp_path, monkeypatch):
    runner = CliRunner()
    channel = tmp_path / "channel"
    initialized = runner.invoke(main, ["init", str(channel)])
    assert initialized.exit_code == 0, initialized.output
    monkeypatch.chdir(channel)
    outside = tmp_path / "outside"
    outside.mkdir()
    (channel / "g1/approvals").symlink_to(outside, target_is_directory=True)
    contents = DEMO_POSITIONING.read_bytes()
    (channel / "g1/positioning.yaml").write_bytes(contents)
    revision = hashlib.sha256(contents).hexdigest()

    result = runner.invoke(main, ["g1", "approve", revision, "--by", "Owner"])

    assert result.exit_code == 1
    assert "outside the channel" in result.output
    assert not list(outside.iterdir())
    assert not (channel / "g1/active").exists()


def test_g1_refuses_an_active_file_linked_to_settings(tmp_path, monkeypatch):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    initialized = runner.invoke(main, ["init"])
    assert initialized.exit_code == 0, initialized.output
    settings = tmp_path / "channel.yaml"
    (tmp_path / "g1/active").symlink_to(settings)
    contents = DEMO_POSITIONING.read_bytes()
    (tmp_path / "g1/positioning.yaml").write_bytes(contents)
    revision = hashlib.sha256(contents).hexdigest()

    result = runner.invoke(main, ["g1", "approve", revision, "--by", "Owner"])

    assert result.exit_code == 1
    assert "Active G1 revision must be an independent file" in result.output
    assert settings.read_text() == "max_retries: 2\n"


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_g1_refuses_to_activate_a_snapshot_linked_to_the_draft(tmp_path, monkeypatch, link):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    initialized = runner.invoke(main, ["init"])
    assert initialized.exit_code == 0, initialized.output
    draft = tmp_path / "g1/positioning.yaml"
    contents = DEMO_POSITIONING.read_bytes()
    draft.write_bytes(contents)
    revision = hashlib.sha256(contents).hexdigest()
    snapshot = tmp_path / f"g1/revisions/{revision}.yaml"
    snapshot.parent.mkdir()
    if link == "symlink":
        snapshot.symlink_to(draft)
    else:
        snapshot.hardlink_to(draft)

    result = runner.invoke(main, ["g1", "approve", revision, "--by", "Owner"])

    assert result.exit_code == 1
    assert "independent file" in result.output
    assert not (tmp_path / "g1/approvals").exists()


def test_interrupted_g1_activation_keeps_the_previous_revision_until_retry(tmp_path, monkeypatch):
    runner = CliRunner()
    monkeypatch.chdir(tmp_path)
    initialized = runner.invoke(main, ["init"])
    assert initialized.exit_code == 0, initialized.output
    original = DEMO_POSITIONING.read_bytes()
    draft = tmp_path / "g1/positioning.yaml"
    draft.write_bytes(original)
    revision_a = hashlib.sha256(original).hexdigest()
    approved = runner.invoke(main, ["g1", "approve", revision_a, "--by", "Owner"])
    assert approved.exit_code == 0, approved.output

    replacement = original.replace(b"Clear and curious", b"Calm and curious")
    draft.write_bytes(replacement)
    revision_b = hashlib.sha256(replacement).hexdigest()
    active = tmp_path / "g1/active"
    replace = Path.replace

    def fail_setting_active_revision(self, target):
        if target == active:
            raise PermissionError("Cannot replace the active revision")
        return replace(self, target)

    command = ["g1", "approve", revision_b, "--by", "Owner"]
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_setting_active_revision)
        interrupted = runner.invoke(main, command)
    assert interrupted.exit_code == 1
    assert "Cannot replace the active revision" in interrupted.output
    assert active.read_text() == revision_a + "\n"
    approval_path = tmp_path / f"g1/approvals/{revision_b}.json"
    original_record = approval_path.read_bytes()

    retried = runner.invoke(main, command)

    assert retried.exit_code == 0, retried.output
    assert active.read_text() == revision_b + "\n"
    assert approval_path.read_bytes() == original_record


def test_new_requires_approved_positioning_and_pins_each_video_to_its_revision(tmp_path, monkeypatch):
    runner = CliRunner()
    channel = tmp_path / "channel"
    source = tmp_path / "pack-source"
    for arguments in (["init", str(channel)], ["init", "--pack", "demo", str(source)]):
        result = runner.invoke(main, arguments)
        assert result.exit_code == 0, result.output
    monkeypatch.chdir(channel)
    brief = tmp_path / "brief.md"
    brief.write_text("Explain why rain beads on some surfaces.\n")
    draft = channel / "g1/positioning.yaml"
    original = DEMO_POSITIONING.read_bytes()
    revision_a = hashlib.sha256(original).hexdigest()
    draft.write_bytes(original)

    def create_video(name):
        return runner.invoke(main, ["new", name, "--pipeline", "demo.text", "--brief", str(brief)])

    def recorded_revision(name):
        state = json.loads((channel / "videos" / name / "state.json").read_bytes())
        assert state["schema_version"] == 1
        return state["g1_revision"]

    blocked = create_video("unapproved")
    assert blocked.exit_code == 1
    assert "G1" in blocked.output
    assert not (channel / "videos").exists()

    approved = runner.invoke(main, ["g1", "approve", revision_a, "--by", "Owner"])
    assert approved.exit_code == 0, approved.output
    copytree(source / "packs/demo", channel / "packs/demo")
    first = create_video("first")
    assert first.exit_code == 0, first.output
    assert recorded_revision("first") == revision_a

    replacement = original.replace(b"Clear and curious", b"Calm and curious")
    draft.write_bytes(replacement)
    (channel / "g1/research.md").write_text("Two more examples to look up.\n")
    revision_b = hashlib.sha256(replacement).hexdigest()
    shown = runner.invoke(main, ["g1", "show"])
    assert shown.exit_code == 0, shown.output
    assert f"G1 revision: {revision_b}" in shown.output
    assert f"Active revision: {revision_a}" in shown.output
    during_draft = create_video("during-draft")
    assert during_draft.exit_code == 0, during_draft.output
    assert recorded_revision("during-draft") == revision_a

    stale = runner.invoke(main, ["g1", "approve", revision_a, "--by", "Owner"])
    assert stale.exit_code == 1
    assert "does not match" in stale.output
    assert (channel / "g1/active").read_text() == revision_a + "\n"

    approved = runner.invoke(main, ["g1", "approve", revision_b, "--by", "Owner"])
    assert approved.exit_code == 0, approved.output
    later = create_video("later")
    assert later.exit_code == 0, later.output
    assert recorded_revision("later") == revision_b

    ticked = runner.invoke(main, ["tick", "first"])
    assert ticked.exit_code == 0, ticked.output
    assert recorded_revision("first") == revision_a
    assert (channel / f"g1/revisions/{revision_a}.yaml").read_bytes() == original
