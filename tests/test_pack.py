import hashlib
import json
from pathlib import Path
from shutil import copytree

import pytest
from click.testing import CliRunner

from reel.cli import main

DEMO_POSITIONING = Path(__file__).resolve().parents[1] / "examples/demo-positioning.yaml"


def test_pack_add_copies_a_kit_pack_into_an_initialized_channel_and_records_its_baseline(
    tmp_path, monkeypatch
):
    runner = CliRunner()
    channel = tmp_path / "channel"
    with_pack = tmp_path / "with-pack"
    assert runner.invoke(main, ["init", str(channel)]).exit_code == 0
    assert runner.invoke(main, ["init", "--pack", "demo", str(with_pack)]).exit_code == 0

    monkeypatch.chdir(channel)
    added = runner.invoke(main, ["pack", "add", "demo"])

    assert added.exit_code == 0, added.output
    pack_yaml = (channel / "packs/demo/pack.yaml").read_bytes()
    write_sh = (channel / "packs/demo/write.sh").read_bytes()
    expected_records = [
        ["f", "pack.yaml", hashlib.sha256(pack_yaml).hexdigest()],
        ["f", "write.sh", hashlib.sha256(write_sh).hexdigest()],
    ]
    expected_digest = hashlib.sha256(json.dumps(expected_records).encode("utf-8")).hexdigest()
    assert (channel / "packs/.installed/demo").read_text() == expected_digest + "\n"
    assert (with_pack / "packs/.installed/demo").read_text() == expected_digest + "\n"

    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output


def test_pack_add_refuses_invalid_missing_or_existing_packs_without_modifying_files(tmp_path, monkeypatch):
    runner = CliRunner()
    channel = tmp_path / "channel"
    assert runner.invoke(main, ["init", "--pack", "demo", str(channel)]).exit_code == 0
    monkeypatch.chdir(channel)

    custom_script = "echo 'keep my local edit' > \"$REEL_STAGING/script.md\"\n"
    (channel / "packs/demo/write.sh").write_text(custom_script)
    baseline = (channel / "packs/.installed/demo").read_bytes()

    duplicate = runner.invoke(main, ["pack", "add", "demo"])
    assert duplicate.exit_code == 1
    assert "already exists" in duplicate.output
    assert "reel pack update demo" in duplicate.output
    assert (channel / "packs/demo/write.sh").read_text() == custom_script
    assert (channel / "packs/.installed/demo").read_bytes() == baseline

    invalid = runner.invoke(main, ["pack", "add", "../demo"])
    assert invalid.exit_code == 1
    assert "Invalid pack name" in invalid.output

    missing = runner.invoke(main, ["pack", "add", "unknown"])
    assert missing.exit_code == 1
    assert "Pack 'unknown' does not ship with the kit." in missing.output

    # Empty directory, broken symlink, regular file, and case-colliding directory are all refused.
    kit = tmp_path / "kit"
    for extra_name in ("empty", "dangling", "plain", "cased"):
        pack_src = kit / extra_name
        pack_src.mkdir(parents=True)
        (pack_src / "pack.yaml").write_bytes((channel / "packs/demo/pack.yaml").read_bytes())
        (pack_src / "write.sh").write_bytes((channel / "packs/demo/write.sh").read_bytes())

    from reel import pack as pack_module

    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)
    (channel / "packs/empty").mkdir()
    (channel / "packs/dangling").symlink_to(tmp_path / "nowhere")
    (channel / "packs/plain").write_text("not a directory\n")
    (channel / "packs/Cased").mkdir()

    empty_res = runner.invoke(main, ["pack", "add", "empty"])
    assert empty_res.exit_code == 1
    assert "reel pack update empty" in empty_res.output
    assert list((channel / "packs/empty").iterdir()) == []

    dangling_res = runner.invoke(main, ["pack", "add", "dangling"])
    assert dangling_res.exit_code == 1
    assert (channel / "packs/dangling").is_symlink()

    plain_res = runner.invoke(main, ["pack", "add", "plain"])
    assert plain_res.exit_code == 1
    assert (channel / "packs/plain").read_text() == "not a directory\n"

    cased_res = runner.invoke(main, ["pack", "add", "cased"])
    assert cased_res.exit_code == 1
    assert "Cased" in cased_res.output


def test_pack_update_applies_new_kit_changes_with_diff_when_channel_copy_is_unmodified(tmp_path, monkeypatch):
    from reel import pack as pack_module

    kit = tmp_path / "kit"
    demo_kit = kit / "demo"
    demo_kit.mkdir(parents=True)
    (demo_kit / "pack.yaml").write_text(
        """\
pipelines:
  text:
    stages:
      - id: write
        executor: command
        command: [sh, write.sh]
        uses: [write.sh]
        produces:
          script:
            path: script.md
"""
    )
    (demo_kit / "write.sh").write_text('cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n')
    (demo_kit / "obsolete.txt").write_text("remove in v2\n")
    (demo_kit / "empty_old.txt").write_bytes(b"")
    (demo_kit / "icon.bin").write_bytes(b"\x00\x01\x02")
    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)

    runner = CliRunner()
    channel = tmp_path / "channel"
    assert runner.invoke(main, ["init", str(channel)]).exit_code == 0
    monkeypatch.chdir(channel)

    # Updating a pack that is not installed fails even with --force or an orphan marker.
    (channel / "packs/.installed").mkdir(parents=True)
    (channel / "packs/.installed/demo").write_text("0" * 64 + "\n")
    not_installed = runner.invoke(main, ["pack", "update", "demo", "--force"])
    assert not_installed.exit_code == 1
    assert "reel pack add demo" in not_installed.output

    assert runner.invoke(main, ["pack", "add", "demo"]).exit_code == 0

    # Approve G1 and complete a video so we can verify pack update never touches state.json.
    positioning = DEMO_POSITIONING.read_bytes()
    (channel / "g1/positioning.yaml").write_bytes(positioning)
    rev = hashlib.sha256(positioning).hexdigest()
    assert runner.invoke(main, ["g1", "approve", rev, "--by", "Owner"]).exit_code == 0
    brief = tmp_path / "brief.md"
    brief.write_text("Brief text.\n")
    assert runner.invoke(main, ["new", "v1", "--pipeline", "demo.text", "--brief", str(brief)]).exit_code == 0
    assert runner.invoke(main, ["tick", "v1"]).exit_code == 0
    state_before = (channel / "videos/v1/state.json").read_bytes()

    # No-op when kit is unchanged.
    current = runner.invoke(main, ["pack", "update", "demo"])
    assert current.exit_code == 0, current.output
    assert "up to date" in current.output
    assert "---" not in current.output

    # Advance kit to v2: modify write.sh + chmod +x, remove obsolete.txt, add helper.txt, change binary.
    (demo_kit / "write.sh").write_text('printf "v2: "; cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n')
    (demo_kit / "write.sh").chmod(0o755)
    (demo_kit / "obsolete.txt").unlink()
    (demo_kit / "empty_old.txt").unlink()
    (demo_kit / "helper.txt").write_text("added in v2\n")
    (demo_kit / "empty_new.txt").write_bytes(b"")
    (demo_kit / "icon.bin").write_bytes(b"\x00\x09\x09")

    updated = runner.invoke(main, ["pack", "update", "demo"])
    assert updated.exit_code == 0, updated.output
    assert "--- packs/demo/write.sh" in updated.output
    assert "+++ kit/demo/write.sh" in updated.output
    assert "old mode 100644" in updated.output
    assert "new mode 100755" in updated.output
    assert "--- packs/demo/obsolete.txt" in updated.output
    assert "--- packs/demo/empty_old.txt" in updated.output
    assert "+++ kit/demo/helper.txt" in updated.output
    assert "+++ kit/demo/empty_new.txt" in updated.output
    assert "Binary files packs/demo/icon.bin and kit/demo/icon.bin differ" in updated.output

    assert not (channel / "packs/demo/obsolete.txt").exists()
    assert (channel / "packs/demo/helper.txt").read_text() == "added in v2\n"
    assert (channel / "packs/demo/icon.bin").read_bytes() == b"\x00\x09\x09"
    assert (channel / "packs/demo/write.sh").stat().st_mode & 0o100
    assert (channel / "videos/v1/state.json").read_bytes() == state_before
    assert "write: complete" in runner.invoke(main, ["status", "v1"]).output


def test_pack_update_preserves_local_edits_across_three_hash_states_until_forced(tmp_path, monkeypatch):
    from reel import pack as pack_module

    kit = tmp_path / "kit"
    demo_kit = kit / "demo"
    demo_kit.mkdir(parents=True)
    (demo_kit / "pack.yaml").write_text(
        """\
pipelines:
  text:
    stages:
      - id: write
        executor: command
        command: [sh, write.sh]
        uses: [write.sh]
        produces:
          script:
            path: script.md
"""
    )
    (demo_kit / "write.sh").write_text('cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n')
    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)

    runner = CliRunner()
    channel = tmp_path / "channel"
    assert runner.invoke(main, ["init", "--pack", "demo", str(channel)]).exit_code == 0
    monkeypatch.chdir(channel)

    # Case A: Kit unchanged (H_installed == H_kit), owner edited channel copy.
    local_v1 = 'echo "custom v1" > "$REEL_STAGING/script.md"\n'
    (channel / "packs/demo/write.sh").write_text(local_v1)
    (channel / "packs/demo/custom.txt").write_text("owner note\n")

    unchanged_kit = runner.invoke(main, ["pack", "update", "demo"])
    assert unchanged_kit.exit_code == 0, unchanged_kit.output
    assert "keeping local edits" in unchanged_kit.output
    assert "--force" not in unchanged_kit.output
    assert (channel / "packs/demo/write.sh").read_text() == local_v1
    assert (channel / "packs/demo/custom.txt").read_text() == "owner note\n"

    # Case B: Kit advances to v2 while channel has local edits -> conflict (exit 1, disk untouched).
    kit_v2 = 'echo "kit v2" > "$REEL_STAGING/script.md"\n'
    (demo_kit / "write.sh").write_text(kit_v2)

    conflict = runner.invoke(main, ["pack", "update", "demo"])
    assert conflict.exit_code == 1
    assert "--- packs/demo/write.sh" in conflict.output
    assert "+++ kit/demo/write.sh" in conflict.output
    assert "--- packs/demo/custom.txt" in conflict.output
    assert "+++ /dev/null" in conflict.output
    assert "local edits" in conflict.output
    assert "--force" in conflict.output
    assert (channel / "packs/demo/write.sh").read_text() == local_v1
    assert (channel / "packs/demo/custom.txt").read_text() == "owner note\n"

    # Confirming with --force prints the diff, replaces the tree (removing custom.txt), and updates marker.
    forced = runner.invoke(main, ["pack", "update", "demo", "--force"])
    assert forced.exit_code == 0, forced.output
    assert "--- packs/demo/write.sh" in forced.output
    assert "--- packs/demo/custom.txt" in forced.output
    assert (channel / "packs/demo/write.sh").read_text() == kit_v2
    assert not (channel / "packs/demo/custom.txt").exists()

    # Explicit --force when H_installed == H_kit also resets local edits back to the kit copy.
    (channel / "packs/demo/write.sh").write_text(local_v1)
    reset = runner.invoke(main, ["pack", "update", "demo", "--force"])
    assert reset.exit_code == 0, reset.output
    assert "--- packs/demo/write.sh" in reset.output
    assert (channel / "packs/demo/write.sh").read_text() == kit_v2

    # Legacy channel without packs/.installed/demo: backfills when matching kit, warns when differing.
    marker = channel / "packs/.installed/demo"
    marker.unlink()
    backfilled = runner.invoke(main, ["pack", "update", "demo"])
    assert backfilled.exit_code == 0, backfilled.output
    assert "recorded install baseline" in backfilled.output
    assert marker.is_file()

    marker.unlink()
    (channel / "packs/.installed").rmdir()
    (channel / "packs/demo/write.sh").write_text(local_v1)
    legacy_conflict = runner.invoke(main, ["pack", "update", "demo"])
    assert legacy_conflict.exit_code == 1
    assert "local edits" in legacy_conflict.output
    assert (channel / "packs/demo/write.sh").read_text() == local_v1
    assert not (channel / "packs/.installed").exists()


def test_pack_ignores_runtime_noise_and_empty_directories_across_copy_digest_and_diff(tmp_path, monkeypatch):
    from reel import pack as pack_module

    kit = tmp_path / "kit"
    demo_kit = kit / "demo"
    (demo_kit / "__pycache__").mkdir(parents=True)
    (demo_kit / "empty_kit_dir").mkdir()
    (demo_kit / "__pycache__/helper.cpython-312.pyc").write_bytes(b"\x00pyc")
    (demo_kit / "stale.pyc").write_bytes(b"\x00pyc")
    (demo_kit / ".DS_Store").write_bytes(b"\x00ds")
    (demo_kit / "pack.yaml").write_bytes(
        (Path(__file__).resolve().parents[1] / "src/reel/packs/demo/pack.yaml").read_bytes()
    )
    (demo_kit / "write.sh").write_text('cat "$REEL_BRIEF" > "$REEL_STAGING/script.md"\n')
    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)

    runner = CliRunner()
    channel = tmp_path / "channel"
    assert runner.invoke(main, ["init", "--pack", "demo", str(channel)]).exit_code == 0
    monkeypatch.chdir(channel)

    assert not (channel / "packs/demo/__pycache__").exists()
    assert not (channel / "packs/demo/stale.pyc").exists()
    assert not (channel / "packs/demo/.DS_Store").exists()
    assert not (channel / "packs/demo/empty_kit_dir").exists()

    # Runtime bytecode, Finder metadata, and empty dirs in channel do not count as local edits.
    (channel / "packs/demo/__pycache__").mkdir()
    (channel / "packs/demo/__pycache__/run.cpython-312.pyc").write_bytes(b"\x00runtime")
    (channel / "packs/demo/.DS_Store").write_bytes(b"\x00finder")
    (channel / "packs/demo/empty_local_dir").mkdir()

    (demo_kit / "write.sh").write_text('printf "updated\n" > "$REEL_STAGING/script.md"\n')
    updated = runner.invoke(main, ["pack", "update", "demo"])
    assert updated.exit_code == 0, updated.output
    assert ".DS_Store" not in updated.output
    assert "__pycache__" not in updated.output


def test_pack_enforces_symlink_containment_rollback_stage_guard_and_running_video_lock(tmp_path, monkeypatch):
    from fcntl import LOCK_EX, LOCK_NB, flock

    runner = CliRunner()
    channel = tmp_path / "channel"
    assert runner.invoke(main, ["init", "--pack", "demo", str(channel)]).exit_code == 0
    monkeypatch.chdir(channel)

    # 1. Symlink inside packs/demo pointing outside channel never leaks secret bytes in diff.
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_CREDENTIAL_VALUE\n")
    (channel / "packs/demo/leak.txt").symlink_to(secret)

    leaked = runner.invoke(main, ["pack", "update", "demo", "--force"])
    assert "TOP_SECRET_CREDENTIAL_VALUE" not in leaked.output
    assert leaked.exit_code == 0, leaked.output
    assert not (channel / "packs/demo/leak.txt").exists()
    assert secret.read_text() == "TOP_SECRET_CREDENTIAL_VALUE\n"

    # Also check conflict diff without --force when marker differs and symlink replaces write.sh.
    (channel / "packs/demo/write.sh").unlink()
    (channel / "packs/demo/write.sh").symlink_to(secret)
    (channel / "packs/.installed/demo").write_text("0" * 64 + "\n")
    conflict_symlink = runner.invoke(main, ["pack", "update", "demo"])
    assert conflict_symlink.exit_code == 1
    assert "TOP_SECRET_CREDENTIAL_VALUE" not in conflict_symlink.output
    assert conflict_symlink.output.count("--- ") == 1
    assert runner.invoke(main, ["pack", "update", "demo", "--force"]).exit_code == 0
    assert secret.read_text() == "TOP_SECRET_CREDENTIAL_VALUE\n"

    # Approve G1 early so g1/active holds a real SHA-256 hex digest inside the channel.
    positioning = DEMO_POSITIONING.read_bytes()
    (channel / "g1/positioning.yaml").write_bytes(positioning)
    rev = hashlib.sha256(positioning).hexdigest()
    assert runner.invoke(main, ["g1", "approve", rev, "--by", "Owner"]).exit_code == 0
    active_g1 = channel / "g1/active"

    # 2. Corrupted or in-channel-linked packs/.installed/demo is rejected by check, update, and add.
    marker = channel / "packs/.installed/demo"
    valid_marker = marker.read_bytes()
    marker.write_text("not-a-sha256\n")
    bad_check = runner.invoke(main, ["check"])
    assert bad_check.exit_code == 1
    assert "Invalid installed pack digest" in bad_check.output
    assert runner.invoke(main, ["pack", "update", "demo", "--force"]).exit_code == 1

    for link_kind in ("symlink", "hardlink"):
        marker.unlink()
        if link_kind == "symlink":
            marker.symlink_to(active_g1)
        else:
            marker.hardlink_to(active_g1)
        linked_check = runner.invoke(main, ["check"])
        assert linked_check.exit_code == 1
        assert "independent file" in linked_check.output
        linked_update = runner.invoke(main, ["pack", "update", "demo", "--force"])
        assert linked_update.exit_code == 1
        assert "independent file" in linked_update.output
        assert active_g1.read_text() == rev + "\n"
    marker.unlink()
    marker.write_bytes(valid_marker)

    # Local/renamed pack without a marker still passes reel check.
    (channel / "packs/local_custom").mkdir()
    (channel / "packs/local_custom/pack.yaml").write_bytes((channel / "packs/demo/pack.yaml").read_bytes())
    (channel / "packs/local_custom/write.sh").write_bytes((channel / "packs/demo/write.sh").read_bytes())
    assert runner.invoke(main, ["check"]).exit_code == 0

    # 3. Rollback when writing packs/.installed/demo fails mid-update preserves old pack and marker.
    from reel import pack as pack_module

    kit = tmp_path / "kit"
    (kit / "demo").mkdir(parents=True)
    (kit / "demo/pack.yaml").write_bytes((channel / "packs/demo/pack.yaml").read_bytes())
    (kit / "demo/write.sh").write_text('echo "new kit" > "$REEL_STAGING/script.md"\n')
    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)

    old_script = (channel / "packs/demo/write.sh").read_bytes()
    real_replace = Path.replace

    def fail_marker_replace(self, target):
        if target == marker:
            raise PermissionError("Cannot replace installed pack digest")
        return real_replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_marker_replace)
        failed_swap = runner.invoke(main, ["pack", "update", "demo"])
    assert failed_swap.exit_code == 1
    assert "Cannot replace installed pack digest" in failed_swap.output
    assert (channel / "packs/demo/write.sh").read_bytes() == old_script
    assert marker.read_bytes() == valid_marker

    # 4. Stage environment guard (REEL_IN_STAGE=1) blocks both pack add and pack update.
    with monkeypatch.context() as patch:
        patch.setenv("REEL_IN_STAGE", "1")
        in_stage_add = runner.invoke(main, ["pack", "add", "demo"])
        in_stage_update = runner.invoke(main, ["pack", "update", "demo", "--force"])
    assert in_stage_add.exit_code == 1
    assert "inside a Reel stage" in in_stage_add.output
    assert in_stage_update.exit_code == 1
    assert "inside a Reel stage" in in_stage_update.output

    # 5. Active video tick.lock blocks pack update before replacing files.
    brief = tmp_path / "brief.md"
    brief.write_text("Rain.\n")
    assert (
        runner.invoke(main, ["new", "busy", "--pipeline", "demo.text", "--brief", str(brief)]).exit_code == 0
    )
    lock_file = channel / "videos/busy/.staging/tick.lock"
    with lock_file.open("a") as lock_handle:
        flock(lock_handle, LOCK_EX | LOCK_NB)
        locked_update = runner.invoke(main, ["pack", "update", "demo"])
    assert locked_update.exit_code == 1
    assert "busy" in locked_update.output
    assert "running" in locked_update.output
    assert (channel / "packs/demo/write.sh").read_bytes() == old_script

    # Once unlocked, retry succeeds cleanly, and tick starting mid-swap is also blocked.
    tick_during_swap = None
    real_install = pack_module.PackSwap.install

    def check_tick_blocked_during_swap(self, prepared, digest, **kwargs):
        nonlocal tick_during_swap
        tick_during_swap = runner.invoke(main, ["tick", "busy"])
        return real_install(self, prepared, digest, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pack_module.PackSwap, "install", check_tick_blocked_during_swap)
        retried = runner.invoke(main, ["pack", "update", "demo"])
    assert retried.exit_code == 0, retried.output
    assert tick_during_swap is not None
    assert tick_during_swap.exit_code == 1
    assert "already running" in tick_during_swap.output
    assert (channel / "packs/demo/write.sh").read_text() == 'echo "new kit" > "$REEL_STAGING/script.md"\n'


def test_pack_recovers_interrupted_swap_and_guards_non_regular_files_and_symlinks(tmp_path, monkeypatch):
    from os import mkfifo

    from reel import pack as pack_module
    from reel.channel import ReelError

    runner = CliRunner()

    # 1. pack update on a fresh channel where packs/ does not exist yet fails cleanly.
    empty_channel = tmp_path / "empty-channel"
    assert runner.invoke(main, ["init", str(empty_channel)]).exit_code == 0
    monkeypatch.chdir(empty_channel)
    no_packs = runner.invoke(main, ["pack", "update", "demo"])
    assert no_packs.exit_code == 1
    assert "reel pack add demo" in no_packs.output

    # 2. Symlinked packs/ or packs/.installed is rejected by add, update, and check.
    outside = tmp_path / "outside"
    outside.mkdir()
    (empty_channel / "packs").symlink_to(outside, target_is_directory=True)
    for command in (["pack", "add", "demo"], ["pack", "update", "demo"], ["check"]):
        res = runner.invoke(main, command)
        assert res.exit_code == 1
        assert "symbolic link" in res.output
    (empty_channel / "packs").unlink()

    # 3. Rollback of pack add when writing packs/.installed/demo fails leaves no pack behind.
    real_replace = Path.replace
    add_marker = empty_channel / "packs/.installed/demo"

    def fail_add_marker(self, target):
        if target == add_marker:
            raise PermissionError("Cannot write initial pack digest")
        return real_replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_add_marker)
        failed_add = runner.invoke(main, ["pack", "add", "demo"])
    assert failed_add.exit_code == 1
    assert "Cannot write initial pack digest" in failed_add.output
    assert not (empty_channel / "packs/demo").exists()
    assert not add_marker.exists()

    assert runner.invoke(main, ["pack", "add", "demo"]).exit_code == 0

    # Symlinked packs/.installed directory is rejected too.
    real_installed = empty_channel / "packs/.installed"
    saved_installed = tmp_path / "saved-installed"
    real_installed.rename(saved_installed)
    real_installed.symlink_to(outside, target_is_directory=True)
    for command in (["pack", "update", "demo"], ["check"]):
        res = runner.invoke(main, command)
        assert res.exit_code == 1
        assert "symbolic link" in res.output
    real_installed.unlink()
    saved_installed.rename(real_installed)

    # 4. Kit pack containing a symlink or FIFO is rejected before touching the channel.
    kit = tmp_path / "kit"
    bad_kit = kit / "bad"
    bad_kit.mkdir(parents=True)
    (bad_kit / "pack.yaml").write_bytes((empty_channel / "packs/demo/pack.yaml").read_bytes())
    (bad_kit / "write.sh").symlink_to(empty_channel / "packs/demo/write.sh")
    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)
    bad_symlink = runner.invoke(main, ["pack", "add", "bad"])
    assert bad_symlink.exit_code == 1
    assert "unsupported non-regular file" in bad_symlink.output
    (bad_kit / "write.sh").unlink()
    mkfifo(bad_kit / "write.sh")
    bad_fifo = runner.invoke(main, ["pack", "add", "bad"])
    assert bad_fifo.exit_code == 1
    assert "unsupported non-regular file" in bad_fifo.output

    # 5. open_regular_nofollow / read_regular_bytes_nofollow rejects a FIFO without blocking.
    fifo_path = tmp_path / "pipe.fifo"
    mkfifo(fifo_path)
    with pytest.raises(ReelError, match="Expected a regular file"):
        pack_module.read_regular_bytes_nofollow(fifo_path)

    # 6. Diff cleanly formats added binary, deleted binary, and symlink -> binary replacement.
    demo_kit = kit / "demo"
    demo_kit.mkdir()
    (demo_kit / "pack.yaml").write_bytes((empty_channel / "packs/demo/pack.yaml").read_bytes())
    (demo_kit / "write.sh").write_bytes((empty_channel / "packs/demo/write.sh").read_bytes())
    (demo_kit / "added.bin").write_bytes(b"\x00added")
    (demo_kit / "icon.bin").write_bytes(b"\x00kit-icon")
    (empty_channel / "packs/demo/removed.bin").write_bytes(b"\x00removed")
    (empty_channel / "packs/demo/icon.bin").symlink_to(outside)

    binary_conflict = runner.invoke(main, ["pack", "update", "demo"])
    assert binary_conflict.exit_code == 1
    assert "Binary files /dev/null and kit/demo/added.bin differ" in binary_conflict.output
    assert "Binary files packs/demo/removed.bin and /dev/null differ" in binary_conflict.output
    assert "--- packs/demo/icon.bin\n+++ /dev/null\n@@ -1 +0,0 @@\n-symbolic link" in binary_conflict.output
    assert (
        "new file mode 100644\nBinary files /dev/null and kit/demo/icon.bin differ" in binary_conflict.output
    )

    # 7. Recovery journal restores packs/demo if interrupted between the two renames.
    journal = empty_channel / "packs/.swap-demo"
    (journal / "candidate").mkdir(parents=True)
    (journal / "ready").touch()
    (empty_channel / "packs/demo").rename(journal / "previous")
    assert not (empty_channel / "packs/demo").exists()

    interrupted_check = runner.invoke(main, ["check"])
    assert interrupted_check.exit_code == 1
    assert "interrupted install or update" in interrupted_check.output

    recovered = runner.invoke(main, ["pack", "update", "demo", "--force"])
    assert recovered.exit_code == 0, recovered.output
    assert not journal.exists()
    assert (empty_channel / "packs/demo/icon.bin").read_bytes() == b"\x00kit-icon"
    assert not (empty_channel / "packs/demo/removed.bin").exists()


@pytest.fixture
def demo_pack_update(tmp_path, monkeypatch):
    from reel import pack as pack_module

    kit = tmp_path / "kit"
    demo = kit / "demo"
    copytree(Path(pack_module.__file__).parent / "packs/demo", demo)
    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)
    runner = CliRunner()
    channel = tmp_path / "channel"
    initialized = runner.invoke(main, ["init", "--pack", "demo", str(channel)])
    assert initialized.exit_code == 0, initialized.output
    monkeypatch.chdir(channel)
    return runner, channel, demo


def test_pack_update_preserves_an_edit_saved_after_the_initial_scan(demo_pack_update, monkeypatch):
    from reel import pack as pack_module

    runner, channel, demo = demo_pack_update
    script = channel / "packs/demo/write.sh"
    marker = channel / "packs/.installed/demo"
    baseline = marker.read_bytes()
    (demo / "write.sh").write_bytes(b"echo kit-v2\n")
    original_diff = pack_module.format_pack_diff

    def save_edit_then_diff(*args):
        script.write_bytes(b"echo saved-local-edit\n")
        return original_diff(*args)

    with monkeypatch.context() as patch:
        patch.setattr(pack_module, "format_pack_diff", save_edit_then_diff)
        update = runner.invoke(main, ["pack", "update", "demo"])

    assert update.exit_code == 1, update.output
    assert "has local edits" in update.output
    assert "-echo saved-local-edit" in update.output
    assert script.read_bytes() == b"echo saved-local-edit\n"
    assert marker.read_bytes() == baseline
    assert not (channel / "packs/.swap-demo").exists()
    forced = runner.invoke(main, ["pack", "update", "demo", "--force"])
    assert forced.exit_code == 0, forced.output
    assert script.read_bytes() == b"echo kit-v2\n"


@pytest.mark.parametrize(
    ("replacement", "expected_hunk"),
    [
        (
            b"after",
            "@@ -1 +1 @@\n-before\n\\ No newline at end of file\n+after\n\\ No newline at end of file\n",
        ),
        (b"before\n", "@@ -1 +1 @@\n-before\n\\ No newline at end of file\n+before\n"),
    ],
)
def test_pack_update_diff_counts_only_file_lines(demo_pack_update, replacement, expected_hunk):
    runner, _, demo = demo_pack_update
    (demo / "note.txt").write_bytes(b"before")
    first_update = runner.invoke(main, ["pack", "update", "demo"])
    assert first_update.exit_code == 0, first_update.output
    (demo / "note.txt").write_bytes(replacement)

    updated = runner.invoke(main, ["pack", "update", "demo"])

    assert updated.exit_code == 0, updated.output
    assert expected_hunk + "Updated pack" in updated.output


@pytest.mark.parametrize("linked_parent", ["videos", "videos/evil", "videos/evil/.staging"])
def test_pack_update_rejects_video_paths_outside_the_channel(demo_pack_update, tmp_path, linked_parent):
    runner, channel, demo = demo_pack_update
    (demo / "write.sh").write_bytes(b"echo kit-v2\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    link = channel / linked_parent
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    if linked_parent == "videos":
        (outside / "evil").mkdir()
    script = channel / "packs/demo/write.sh"
    before = script.read_bytes()

    update = runner.invoke(main, ["pack", "update", "demo"])

    assert update.exit_code == 1, update.output
    assert "outside the channel" in update.output or "must not use a symbolic link" in update.output
    assert script.read_bytes() == before
    assert not list(outside.rglob("tick.lock"))


def test_check_can_run_while_a_pack_baseline_is_being_recorded(demo_pack_update, monkeypatch):
    from reel import storage

    runner, channel, _ = demo_pack_update
    (channel / "packs/.installed/demo").unlink()
    observed = []
    original_tempfile = storage.NamedTemporaryFile

    def check_with_empty_temporary_file(*args, **kwargs):
        stream = original_tempfile(*args, **kwargs)
        observed.append(runner.invoke(main, ["check"]))
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(storage, "NamedTemporaryFile", check_with_empty_temporary_file)
        updated = runner.invoke(main, ["pack", "update", "demo"])

    assert updated.exit_code == 0, updated.output
    assert len(observed) == 1
    assert observed[0].exit_code == 0, observed[0].output
    assert (channel / "packs/.installed/demo").is_file()


@pytest.mark.parametrize("has_baseline", [True, False])
def test_pack_update_recovers_after_publishing_the_new_digest(demo_pack_update, monkeypatch, has_baseline):
    runner, channel, demo = demo_pack_update
    marker = channel / "packs/.installed/demo"
    if not has_baseline:
        marker.unlink()
    script = channel / "packs/demo/write.sh"
    (demo / "write.sh").write_bytes(b"echo kit-v2\n")
    real_replace = Path.replace

    def interrupt_after_marker_replace(self, target):
        result = real_replace(self, target)
        if target == marker:
            raise KeyboardInterrupt
        return result

    args = ["pack", "update", "demo"]
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt_after_marker_replace)
        interrupted = runner.invoke(main, args if has_baseline else [*args, "--force"])
    assert interrupted.exit_code == 1, interrupted.output

    retried = runner.invoke(main, args)

    assert retried.exit_code == 0, retried.output
    assert "keeping local edits" not in retried.output
    assert script.read_bytes() == b"echo kit-v2\n"
    assert not (channel / "packs/.swap-demo").exists()
    checked = runner.invoke(main, ["check"])
    assert checked.exit_code == 0, checked.output
