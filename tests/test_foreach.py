import json
import os
import sys
import threading
from contextlib import nullcontext
from fcntl import LOCK_EX, LOCK_SH, LOCK_UN, flock
from hashlib import sha256

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import approve_positioning, declare_check, replacement_positioning

from reel import video as video_module
from reel.artifacts import Promotion
from reel.cli import main
from reel.positioning import read_active_g1_revision
from reel.video import VideoState


def invoke(*args):
    result = CliRunner().invoke(main, list(args))
    assert result.exit_code == 0, result.output
    return result.output


@pytest.fixture
def scene_pack(channel, tmp_path):
    pack = channel / "packs/demo"
    plan = pack / "scenes.yaml"
    plan.write_text("- {id: intro, data: {text: intro}}\n- {id: end, data: {text: end}}\n")
    (pack / "render.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "item = json.loads(Path(os.environ['REEL_ITEM']).read_text())\n"
        "with Path('render-log').open('a') as log: log.write(item['id'] + '\\n')\n"
        "if Path('fail-' + item['id']).exists(): raise RuntimeError('render unavailable')\n"
        "note = os.environ['REEL_REJECTION_NOTE_FILE']\n"
        "if note: Path('note-' + item['id']).write_text(Path(note).read_text())\n"
        "(Path(os.environ['REEL_STAGING']) / 'clip.txt').write_text(item['data']['text'])\n"
    )
    (pack / "assemble.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "path = json.loads(os.environ['REEL_COLLECTIONS'])['clip']\n"
        "clips = json.loads(Path(path).read_text())['items']\n"
        "text = ' '.join(Path(clip['path']).read_text() for clip in clips)\n"
        "(Path(os.environ['REEL_STAGING']) / 'final.txt').write_text(text)\n"
    )
    (pack / "check-scenes.py").write_text(
        "import os, sys, yaml\n"
        "from pathlib import Path\n"
        "sys.exit(0 if yaml.safe_load(Path(os.environ['REEL_ARTIFACT']).read_text()) else 1)\n"
    )
    (pack / "pack.yaml").write_text(
        yaml.safe_dump(
            {
                "checks": {
                    "nonempty-scenes": {
                        "artifact": "scene-list",
                        "command": [sys.executable, "check-scenes.py"],
                        "uses": ["check-scenes.py"],
                    }
                },
                "pipelines": {
                    "scenes": {
                        "stages": [
                            {
                                "id": "write",
                                "executor": "command",
                                "command": ["sh", "-c", 'cp scenes.yaml "$REEL_STAGING/scenes.yaml"'],
                                "uses": ["scenes.yaml"],
                                "produces": {"scene-list": {"path": "scenes.yaml"}},
                            },
                            {
                                "id": "render",
                                "executor": "command",
                                "command": ["python3", "render.py"],
                                "uses": ["render.py"],
                                "foreach": {"artifact": "scene-list", "format": "yaml"},
                                "produces": {"clip": {"path": "clip.txt"}},
                            },
                            {
                                "id": "assemble",
                                "executor": "command",
                                "command": ["python3", "assemble.py"],
                                "uses": ["assemble.py"],
                                "needs_collections": ["clip"],
                                "produces": {"final": {"path": "final.txt"}},
                            },
                        ]
                    }
                },
            }
        )
    )
    brief = tmp_path / "brief.md"
    brief.write_text("Test scenes.")
    return pack, plan, brief


def start(brief):
    invoke("new", "rain", "--pipeline", "demo.scenes", "--brief", str(brief))


def test_upgrade_rejects_reordered_independent_stages(channel, scene_pack):
    pack, _, brief = scene_pack
    manifest = pack / "pack.yaml"
    config = yaml.safe_load(manifest.read_text())
    pipeline = config["pipelines"]["scenes"]
    write, render, _ = pipeline["stages"]
    seed = {**write, "id": "seed", "produces": {"seed-list": {"path": "scenes.yaml"}}}
    pipeline["stages"] = [write, seed]
    manifest.write_text(yaml.safe_dump(config))
    start(brief)
    invoke("tick", "rain")
    video = channel / "videos/rain"
    before = [(video / path).read_bytes() for path in ("state.json", ".gitignore")]

    pipeline["stages"] = [seed, write, render]
    manifest.write_text(yaml.safe_dump(config))
    invoke("check")
    result = CliRunner().invoke(main, ["upgrade", "rain"])
    assert result.exit_code == 1, result.output
    assert "in their original order" in result.output
    assert [(video / path).read_bytes() for path in ("state.json", ".gitignore")] == before
    assert not (video / ".staging/v1-upgrade").exists()


@pytest.mark.parametrize("blocker", ["absent", "pending", "busy", "snapshot", "approval", "approvals-file"])
def test_refused_work_preserves_legacy_foreach_rollback(channel, scene_pack, blocker):
    pack, _, brief = scene_pack
    manifest = pack / "pack.yaml"
    extended = manifest.read_bytes()
    config = yaml.safe_load(extended)
    pipeline = config["pipelines"]["scenes"]
    pipeline["stages"] = pipeline["stages"][:1]
    original_pack = yaml.safe_dump(config)
    manifest.write_text(original_pack)

    def tightening():
        baseline = read_active_g1_revision(channel)
        draft = replacement_positioning(channel)
        (channel / "g1/positioning.yaml").write_text(draft)
        revision = sha256(draft.encode()).hexdigest()
        return ("g1", "approve", revision, "--by", "Owner", "--tightens-boundary-from", baseline)

    later = channel / "videos/zulu"
    if blocker in {"pending", "busy"}:
        invoke("new", "zulu", "--pipeline", "demo.scenes", "--brief", str(brief))
        if blocker == "pending":
            assert "zulu: pending" in invoke(*tightening())
        else:
            path = later / "state.json"
            legacy = json.loads(path.read_bytes())
            del legacy["video_id"]
            path.write_text(json.dumps(legacy))
    start(brief)
    invoke("tick", "rain")
    video = channel / "videos/rain"
    state = video / "state.json"
    ignore = video / ".gitignore"
    legacy = json.loads(state.read_bytes())
    del legacy["video_id"]
    state.write_bytes(json.dumps(legacy, indent=4).encode() + b"\n\n")
    original = state.read_bytes(), ignore.read_bytes()
    manifest.write_bytes(extended)
    invoke("upgrade", "rain")
    prepared = state.read_bytes(), ignore.read_bytes()
    assert "video_id" not in json.loads(prepared[0])
    backup = video / ".staging/v1-upgrade"
    saved = {path: path.read_bytes() for path in backup.rglob("*") if path.is_file()}
    active = channel / "g1/active"
    before = active.read_bytes()
    if blocker == "absent":
        assert "item is absent" in failure("tick", "rain", "--retry-item", "render[ghost]")
    else:
        command = tightening()
        target = command[2]
        if blocker == "snapshot":
            (channel / f"g1/revisions/{target}.yaml").write_text("changed")
        elif blocker == "approval":
            (channel / f"g1/approvals/{target}.json").write_text("{}")
        elif blocker == "approvals-file":
            approvals = channel / "g1/approvals"
            approvals.rename(channel / "g1/saved-approvals")
            approvals.write_text("not a directory")
        reasons = {
            "pending": "still open",
            "busy": "already running",
            "snapshot": "snapshot has been modified",
            "approval": "invalid G1 approval",
            "approvals-file": "g1/approvals",
        }
        with video_module.lock_video(later) if blocker == "busy" else nullcontext():
            assert reasons[blocker] in failure(*command)

    assert not (pack / "render-log").exists()
    assert active.read_bytes() == before
    assert (state.read_bytes(), ignore.read_bytes()) == prepared
    assert {path: path.read_bytes() for path in backup.rglob("*") if path.is_file()} == saved
    manifest.write_text(original_pack)
    invoke("upgrade", "rain", "--rollback")
    assert (state.read_bytes(), ignore.read_bytes()) == original


def test_legacy_id_is_published_at_foreach_dispatch_not_idle_tick(channel, scene_pack, monkeypatch):
    pack, _, brief = scene_pack
    start(brief)
    invoke("tick", "rain")
    state = channel / "videos/rain/state.json"
    legacy = json.loads(state.read_bytes())
    del legacy["video_id"]
    before = json.dumps(legacy).encode()
    state.write_bytes(before)
    invoke("tick", "rain")
    assert state.read_bytes() == before
    render = pack / "render.py"
    render.write_text(render.read_text() + "\n")
    dispatch = video_module.run_command_process
    published = None

    def observe_dispatch(*args, **kwargs):
        nonlocal published
        monkeypatch.setattr(video_module, "run_command_process", dispatch)
        running = json.loads(state.read_bytes())
        assert running["stages"]["render"]["items"]["intro"]["status"] == "running"
        published = running["video_id"]
        return dispatch(*args, **kwargs)

    monkeypatch.setattr(video_module, "run_command_process", observe_dispatch)
    invoke("tick", "rain")
    assert json.loads(state.read_bytes())["video_id"] == published


def test_foreach_reruns_only_the_changed_scene_and_preserves_assembly_order(channel, scene_pack):
    pack, plan, brief = scene_pack
    start(brief)
    invoke("tick", "rain")
    final = channel / "videos/rain/artifacts/assemble/final.txt"
    assert final.read_text() == "intro end"
    plan.write_text("- {id: end, data: {text: revised}}\n- {id: intro, data: {text: intro}}\n")
    invoke("tick", "rain")
    assert final.read_text() == "revised intro"
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "end"]


def failure(*args):
    result = CliRunner().invoke(main, list(args))
    assert result.exit_code == 1, result.output
    return result.output


def add_gate(pack):
    manifest = pack / "pack.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["pipelines"]["scenes"]["stages"][1]["gate"] = "scenes"
    manifest.write_text(yaml.safe_dump(data))


def revision(gate="scenes"):
    return invoke("gate", "show", "rain", gate).split("Revision: ", 1)[1].splitlines()[0]


def test_command_stages_never_list_guarded_artifacts(channel, scene_pack, monkeypatch):
    # Only agent stages are guarded (ADR-0002). Listing every item's artifacts
    # before each of N command runs made a cold tick quadratic in N.
    _, _, brief = scene_pack
    start(brief)
    listed = []
    original = video_module.guarded_artifacts
    monkeypatch.setattr(
        video_module, "guarded_artifacts", lambda *args: listed.append(args) or original(*args)
    )
    invoke("tick", "rain")
    assert (channel / "videos/rain/artifacts/assemble/final.txt").read_text() == "intro end"
    assert listed == []


def test_retry_item_recovers_the_same_scene_in_every_review_round(channel, scene_pack):
    pack, _, brief = scene_pack
    add_gate(pack)
    start(brief)
    (channel / "channel.yaml").write_text("max_retries: 0\n")
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    fault = pack / "fail-end"
    for note in ("first note", "second note", "third note"):
        invoke("reject", "rain", "scenes", revision(), "--note", note)
        fault.touch()
        # Each rejection starts a fresh budget: one failure exhausts max_retries 0 again.
        assert "render[end]: failed (1/1; retries exhausted)" in failure("tick", "rain")
        assert "render[end]: retries exhausted (1/1)" in failure("tick", "rain")
        fault.unlink()
        # The retry runs only the scene that failed; the one redone before it stays.
        assert "Waiting for gate 'scenes'" in invoke("tick", "rain", "--retry-item", "render[end]")
        assert (pack / "note-end").read_text() == note
    assert (pack / "render-log").read_text().splitlines() == [
        "intro",
        "end",
        *(["intro", "end", "end"] * 3),
    ]
    invoke("approve", "rain", "scenes", revision())
    invoke("tick", "rain")
    assert (channel / "videos/rain/artifacts/assemble/final.txt").read_text() == "intro end"


def test_retry_item_only_targets_an_unfinished_scene_of_a_foreach_stage(channel, scene_pack):
    pack, _, brief = scene_pack
    add_gate(pack)
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    for target, message in (
        ("render[intro]", "render[intro]: item is already complete"),
        ("render[ghost]", "render[ghost]: item is absent"),
        ("assemble[intro]", "Unknown foreach stage 'assemble'"),
        ("render", "Expected --retry-item 'stage[item]'"),
        ("render[Intro]", "Expected --retry-item 'stage[item]'"),
        ("render[intro][end]", "Expected --retry-item 'stage[item]'"),
        ("render[../intro]", "Expected --retry-item 'stage[item]'"),
    ):
        assert message in failure("tick", "rain", "--retry-item", target)
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end"]


def test_tick_retries_only_the_exhausted_scene(channel, scene_pack):
    pack, _, brief = scene_pack
    start(brief)
    (channel / "channel.yaml").write_text("max_retries: 0\n")
    fault = pack / "fail-end"
    fault.touch()
    assert "render[end]: failed" in failure("tick", "rain")
    assert "retries exhausted" in failure("tick", "rain")
    assert "assemble: waiting" in invoke("status", "rain")
    fault.unlink()
    invoke("tick", "rain", "--retry-item", "render[end]")
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "end"]


def test_collection_gate_shows_verified_text_for_each_item(scene_pack):
    pack, plan, brief = scene_pack
    plan.write_text(
        "- {id: intro, data: {text: 'First scene text'}}\n- {id: end, data: {text: 'Last scene text'}}\n"
    )
    add_gate(pack)
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    inspected = revision()

    for status in ("waiting", "approved"):
        if status == "approved":
            invoke("approve", "rain", "scenes", inspected)
        gate = invoke("gate", "show", "rain", "scenes", "--full-content")
        assert f"scenes (render): {status}" in gate
        assert f"Revision: {inspected}" in gate
        assert "First scene text" in gate
        assert "Last scene text" in gate
        paths_only = invoke("gate", "show", "rain", "scenes", "--no-content")
        assert "intro.clip:" in paths_only
        assert "end.clip:" in paths_only
        assert "First scene text" not in paths_only
        assert "Last scene text" not in paths_only


def test_switch_reopens_the_selected_collection_and_later_gate_without_rebuilding(channel, scene_pack):
    pack, _, brief = scene_pack
    manifest = pack / "pack.yaml"
    data = yaml.safe_load(manifest.read_text())
    for stage, gate in zip(data["pipelines"]["scenes"]["stages"], ("script", "scenes", "final"), strict=True):
        stage["gate"] = gate
    manifest.write_text(yaml.safe_dump(data))
    start(brief)
    invoke("new", "other", "--pipeline", "demo.scenes", "--brief", str(brief))

    approved = {}
    for gate in ("script", "scenes", "final"):
        assert f"Waiting for gate {gate!r}" in invoke("tick", "rain")
        approved[gate] = revision(gate)
        invoke("approve", "rain", gate, approved[gate])
    video = channel / "videos/rain"
    final = video / "artifacts/assemble/final.txt"
    final_stamp = final.stat().st_mtime_ns
    other = channel / "videos/other/state.json"
    other_before = other.read_bytes()

    revision_b = approve_positioning(channel, CliRunner(), replacement_positioning(channel))
    state_before = (video / "state.json").read_bytes()
    assert "--return-to" in failure("g1", "switch", "rain", revision_b)
    assert "Unknown gate" in failure("g1", "switch", "rain", revision_b, "--return-to", "absent")
    assert (video / "state.json").read_bytes() == state_before
    invoke("g1", "switch", "rain", revision_b, "--return-to", "scenes")
    assert "script (write): approved" in invoke("status", "rain")
    assert revision("script") == approved["script"]

    first_scene = video / "artifacts/render/items/intro/clip.txt"
    original_scene = first_scene.read_bytes()
    first_scene.unlink()
    assert "Restore the approved artifact" in failure("tick", "rain")
    assert not first_scene.exists()
    first_scene.write_bytes(original_scene)

    for gate in ("scenes", "final"):
        assert f"Waiting for gate {gate!r}" in invoke("tick", "rain")
        assert "does not match" in failure("approve", "rain", gate, approved[gate])
        invoke("approve", "rain", gate, revision(gate))
        history = VideoState.load(video).gates[gate].approval_history
        assert [record.revision for record in history] == [approved[gate]]
    assert "is complete" in invoke("tick", "rain")
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end"]
    assert final.read_text() == "intro end"
    assert final.stat().st_mtime_ns == final_stamp
    assert other.read_bytes() == other_before


def test_collection_gate_reject_resumes_each_item_and_reviews_manual_edit(channel, scene_pack):
    pack, _, brief = scene_pack
    add_gate(pack)
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    old = revision()
    clip = channel / "videos/rain/artifacts/render/items/intro/clip.txt"
    clip.write_text("manually revised")
    edited = revision()
    assert old != edited
    assert "does not match" in failure("approve", "rain", "scenes", old)
    invoke("reject", "rain", "scenes", edited, "--note", "Review the pacing")
    fault = pack / "fail-end"
    fault.touch()
    assert "render[end]: failed" in failure("tick", "rain")
    fault.unlink()
    invoke("tick", "rain")
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "intro", "end", "end"]
    for item in ("intro", "end"):
        assert (pack / f"note-{item}").read_text() == "Review the pacing"
    invoke("approve", "rain", "scenes", revision())
    invoke("tick", "rain")
    assert (channel / "videos/rain/artifacts/assemble/final.txt").read_text() == "intro end"


def test_interrupted_promotion_recovers_and_status_defers_during_tick(channel, scene_pack, monkeypatch):
    pack, _, brief = scene_pack
    start(brief)
    install = Promotion.install
    observed = []

    def interrupt_after_install(promotion, candidate):
        install(promotion, candidate)
        if promotion.item == "end":
            observed.append(invoke("status", "rain"))
            raise KeyboardInterrupt

    monkeypatch.setattr(Promotion, "install", interrupt_after_install)
    assert "Aborted!" in failure("tick", "rain")
    assert "Tick active; verification deferred." in observed[0]
    assert "Interrupted; run reel tick." in invoke("status", "rain")
    monkeypatch.setattr(Promotion, "install", install)
    invoke("tick", "rain")
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "end"]
    assert (channel / "videos/rain/artifacts/assemble/final.txt").read_text() == "intro end"


def test_retired_item_stays_in_git_layout_but_not_collection(channel, scene_pack):
    pack, plan, brief = scene_pack
    start(brief)
    invoke("tick", "rain")
    video = channel / "videos/rain"
    plan.write_text("- {id: end, data: {text: end}}\n")
    invoke("tick", "rain")
    assert (video / "artifacts/assemble/final.txt").read_text() == "end"
    assert (video / "artifacts/render/items/intro/clip.txt").read_text() == "intro"
    state = json.loads((video / "state.json").read_text())
    assert state["schema_version"] == 2
    assert set(state["stages"]["render"]["items"]) == {"intro", "end"}
    plan.write_text("- {id: end, data: {text: end}}\n- {id: intro, data: {text: intro}}\n")
    invoke("tick", "rain")
    assert (video / "artifacts/assemble/final.txt").read_text() == "end intro"
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end"]


def test_consumer_does_not_promote_when_a_collection_member_changes(channel, scene_pack):
    pack, _, brief = scene_pack
    start(brief)
    invoke("tick", "rain")
    final = channel / "videos/rain/artifacts/assemble/final.txt"
    script = pack / "assemble.py"
    script.write_text(
        script.read_text() + "\nPath(clips[0]['path']).write_text('changed while assembling')\n"
    )
    assert "render[intro].clip: collection artifact changed" in failure("tick", "rain")
    assert final.read_text() == "intro end"
    assert "render[intro].clip: modified" in invoke("status", "rain")


def test_invalid_scene_list_does_not_start_any_items(scene_pack):
    pack, plan, brief = scene_pack
    plan.write_text("- {id: intro, data: {text: intro}}\n- {id: intro, data: {text: duplicate}}\n")
    start(brief)
    assert "Item IDs must be unique" in failure("tick", "rain")
    assert not (pack / "render-log").exists()


def test_new_manifest_order_and_same_bytes_have_separate_invalidation(channel, scene_pack):
    pack, plan, brief = scene_pack
    start(brief)
    invoke("tick", "rain")
    final = channel / "videos/rain/artifacts/assemble/final.txt"
    plan.write_text("- {id: end, data: {text: end}}\n- {id: intro, data: {text: intro}}\n")
    invoke("tick", "rain")
    assert final.read_text() == "end intro"
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end"]
    assembled = final.stat().st_ino
    plan.write_text("- {id: end, data: {text: end, extra: ignored}}\n- {id: intro, data: {text: intro}}\n")
    invoke("tick", "rain")
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "end"]
    assert final.stat().st_ino == assembled


def test_missing_media_rebuilds_one_item_and_preserves_matching_gate_approval(channel, scene_pack):
    pack, _, brief = scene_pack
    add_gate(pack)
    manifest = pack / "pack.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["pipelines"]["scenes"]["stages"][1]["produces"]["clip"]["media"] = True
    manifest.write_text(yaml.safe_dump(data))
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    accepted = revision()
    invoke("approve", "rain", "scenes", accepted)
    invoke("tick", "rain")
    video = channel / "videos/rain"
    assert "/artifacts/render/items/" in (video / ".gitignore").read_text()
    (video / "artifacts/render/items/end/clip.txt").unlink()
    assert "render[end].clip: missing" in invoke("status", "rain")
    assert "is complete" in invoke("tick", "rain")
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "end"]
    assert revision() == accepted


def test_foreach_pipeline_change_preserves_existing_v1_state(channel, scene_pack):
    pack, _, brief = scene_pack
    manifest = pack / "pack.yaml"
    current = manifest.read_text()
    data = yaml.safe_load(current)
    _, render, assemble = data["pipelines"]["scenes"]["stages"]
    del render["foreach"], assemble["needs_collections"]
    assemble["needs"] = ["clip"]
    manifest.write_text(yaml.safe_dump(data))
    start(brief)
    state = channel / "videos/rain/state.json"
    original = state.read_bytes()
    manifest.write_text(current)
    assert "v1 video cannot use foreach" in invoke("status", "rain")
    assert "v1 video cannot use foreach" in failure("tick", "rain")
    assert state.read_bytes() == original


def test_pack_check_rejects_an_empty_scene_list(scene_pack):
    pack, plan, brief = scene_pack
    plan.write_text("[]\n")
    start(brief)
    assert "nonempty-scenes" in failure("tick", "rain")
    assert not (pack / "render-log").exists()


def gate_paths():
    shown = invoke("gate", "show", "rain", "scenes")
    return [line.split(":", 1)[0].strip() for line in shown.splitlines() if ".clip:" in line]


def test_reorder_and_delete_change_the_reviewed_set_without_rendering(channel, scene_pack):
    pack, plan, brief = scene_pack
    add_gate(pack)
    start(brief)
    final = channel / "videos/rain/artifacts/assemble/final.txt"
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    invoke("approve", "rain", "scenes", revision())
    invoke("tick", "rain")
    assert final.read_text() == "intro end"

    # The gate approves an ordered set, so a new order is reviewed again.
    plan.write_text("- {id: end, data: {text: end}}\n- {id: intro, data: {text: intro}}\n")
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    assert gate_paths() == ["end.clip", "intro.clip"]
    assert final.read_text() == "intro end"
    invoke("approve", "rain", "scenes", revision())
    invoke("tick", "rain")
    assert final.read_text() == "end intro"

    plan.write_text("- {id: end, data: {text: end}}\n")
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    assert gate_paths() == ["end.clip"]
    # The assembly keeps the approved set until the new one is approved.
    assert final.read_text() == "end intro"
    invoke("approve", "rain", "scenes", revision())
    invoke("tick", "rain")
    assert final.read_text() == "end"
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end"]


def test_an_interrupted_rejection_resumes_each_item_with_the_note(channel, scene_pack, monkeypatch):
    pack, _, brief = scene_pack
    add_gate(pack)
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    invoke("reject", "rain", "scenes", revision(), "--note", "warmer light")
    install = Promotion.install

    def interrupt_intro(promotion, candidate):
        if promotion.item == "intro":
            raise KeyboardInterrupt
        install(promotion, candidate)

    monkeypatch.setattr(Promotion, "install", interrupt_intro)
    assert "Aborted!" in failure("tick", "rain")
    status = invoke("status", "rain")
    assert "render: blocked — 0/2 recorded complete. render[intro]. Interrupted; run reel tick." in status
    monkeypatch.setattr(Promotion, "install", install)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "intro", "intro", "end"]
    assert (pack / "note-intro").read_text() == "warmer light"
    assert (pack / "note-end").read_text() == "warmer light"
    assert not (channel / "videos/rain/artifacts/assemble").exists()


def add_clip_check(pack):
    (pack / "check-clip.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "text = Path(os.environ['REEL_ARTIFACT']).read_text()\n"
        "with Path('check-log').open('a') as log: log.write(text + '\\n')\n"
        "if 'bad' in text: print('Detailed check output')\n"
        "sys.exit(1 if 'bad' in text else 0)\n"
    )
    manifest = pack / "pack.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["checks"]["clip-ok"] = {
        "artifact": "clip",
        "command": [sys.executable, "check-clip.py"],
        "uses": ["check-clip.py"],
    }
    manifest.write_text(yaml.safe_dump(data))


def test_cached_check_details_follow_video_and_current_item_scope(channel, scene_pack):
    pack, plan, brief = scene_pack
    checker = pack / "check-scope.sh"
    checker.write_text(
        "printf '.\\n' >> scope.runs\nprintf 'DETAIL-RUN-%d\\n' \"$(wc -l < scope.runs)\"\nexit 1\n"
    )
    declare_check(pack, "pack.yaml", "scoped", "clip", ["sh", checker.name], uses=[checker.name])
    intro = "- {id: intro, data: {text: same}}\n"
    end = "- {id: end, data: {text: same}}\n"
    plan.write_text(intro + end)
    start(brief)

    assert "DETAIL-RUN-1" in failure("tick", "rain")
    assert "cached result: DETAIL-RUN-1" in failure("tick", "rain")
    plan.write_text(end + intro)
    assert "DETAIL-RUN-2" in failure("tick", "rain")

    invoke("new", "other", "--pipeline", "demo.scenes", "--brief", str(brief))
    assert "DETAIL-RUN-3" in failure("tick", "other")
    assert "cached result: DETAIL-RUN-3" in failure("tick", "other")
    rain = invoke("status", "rain")
    assert "render[intro]: Check pack demo/scoped did not pass for artifact 'clip': DETAIL-RUN-1" in rain
    assert "render[end]: Check pack demo/scoped did not pass for artifact 'clip': DETAIL-RUN-2" in rain
    assert "DETAIL-RUN-3" not in rain
    other = invoke("status", "other")
    assert "DETAIL-RUN-3" in other
    assert "DETAIL-RUN-1" not in other
    assert "DETAIL-RUN-2" not in other
    assert (pack / "scope.runs").read_text().splitlines() == [".", ".", "."]

    # Status sees the current list before a tick can prune the retired item's record.
    (channel / "videos/rain/artifacts/write/scenes.yaml").write_text(end)
    current = invoke("status", "rain")
    assert "DETAIL-RUN-2" in current
    assert "DETAIL-RUN-1" not in current


def test_interrupted_foreach_status_keeps_other_failed_item_detail(channel, scene_pack, monkeypatch):
    pack, plan, brief = scene_pack
    add_clip_check(pack)
    intro = "- {id: intro, data: {text: bad intro}}\n"
    end = "- {id: end, data: {text: end}}\n"
    plan.write_text(intro + end)
    start(brief)
    first = failure("tick", "rain")
    assert "render[intro]: failed" in first
    assert "Detailed check output" in first

    plan.write_text(end + intro)
    install = Promotion.install

    def interrupt(promotion, candidate):
        if promotion.item == "end":
            raise KeyboardInterrupt
        install(promotion, candidate)

    monkeypatch.setattr(Promotion, "install", interrupt)
    assert "Aborted!" in failure("tick", "rain")

    status = invoke("status", "rain")
    assert "render: blocked" in status
    assert "render[end]" in status
    assert "Interrupted; run reel tick." in status
    assert (
        "render[intro]: Check pack demo/clip-ok did not pass for artifact 'clip': Detailed check output"
        in status
    )

    (channel / "videos/rain/artifacts/write/scenes.yaml").write_text(end)
    retired = invoke("status", "rain")
    assert "Interrupted; run reel tick." in retired
    assert "render[intro]" not in retired
    assert "Detailed check output" not in retired
    assert (pack / "check-log").read_text().splitlines() == ["bad intro", "end"]


def test_approval_reruns_only_the_checks_of_edited_items(channel, scene_pack):
    pack, _, brief = scene_pack
    add_gate(pack)
    add_clip_check(pack)
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    checked = pack / "check-log"
    assert checked.read_text().splitlines() == ["intro", "end"]

    clip = channel / "videos/rain/artifacts/render/items/end/clip.txt"
    clip.write_text("bad edit")
    message = failure("approve", "rain", "scenes", revision())
    assert "render[end]:" in message
    assert "Detailed check output" in message
    shown = invoke("gate", "show", "rain", "scenes")
    assert "Review issue: render[end]:" in shown
    assert "Detailed check output" not in shown
    gate = VideoState.load(channel / "videos/rain").gates["scenes"]
    assert gate.error is not None
    assert gate.error.startswith("render[end]:")
    assert "\n" not in gate.error
    # Only the edited item's check was stale; the other item's pass still holds.
    assert checked.read_text().splitlines() == ["intro", "end", "bad edit"]
    clip.write_text("good edit")
    invoke("approve", "rain", "scenes", revision())
    assert checked.read_text().splitlines() == ["intro", "end", "bad edit", "good edit"]
    invoke("tick", "rain")
    assert (channel / "videos/rain/artifacts/assemble/final.txt").read_text() == "intro good edit"


@pytest.fixture
def status_probe(channel):
    """Hold the video lock as `reel status` probes it, then let go shortly after."""

    def probe(seconds=0.05):
        lock = os.open(channel / "videos/rain/.staging/tick.lock", os.O_RDONLY)
        flock(lock, LOCK_SH)

        def release():
            flock(lock, LOCK_UN)
            os.close(lock)

        timer = threading.Timer(seconds, release)
        timer.start()
        return timer

    return probe


def test_a_status_probe_does_not_make_tick_or_approve_fail(channel, scene_pack, status_probe):
    pack, _, brief = scene_pack
    add_gate(pack)
    start(brief)
    (channel / "videos/rain/.staging").mkdir(exist_ok=True)
    (channel / "videos/rain/.staging/tick.lock").touch()
    status_probe().join(0)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    shown = revision()
    status_probe()
    invoke("approve", "rain", "scenes", shown)
    status_probe()
    assert "is complete" in invoke("tick", "rain")


def test_gate_show_retries_when_state_changes_during_inspection(channel, scene_pack, monkeypatch):
    pack, _, brief = scene_pack
    add_gate(pack)
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    video = channel / "videos/rain"
    inspect = video_module.inspect_pipeline
    rewrites = []

    def rewrite_state_once(*args):
        if not rewrites:
            rewrites.append(True)
            VideoState.load(video).save(video)
        return inspect(*args)

    monkeypatch.setattr(video_module, "inspect_pipeline", rewrite_state_once)
    assert "scenes (render): waiting" in invoke("gate", "show", "rain", "scenes")
    assert rewrites


@pytest.mark.parametrize("gate", [[], ["scenes"]])
def test_gate_show_during_a_tick_says_to_retry_later(channel, scene_pack, gate):
    pack, _, brief = scene_pack
    add_gate(pack)
    start(brief)
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
    lock = os.open(channel / "videos/rain/.staging/tick.lock", os.O_RDONLY)
    try:
        flock(lock, LOCK_EX)
        message = failure("gate", "show", "rain", *gate)
    finally:
        os.close(lock)
    assert "Video 'rain' is being ticked; run reel gate show again when the tick ends." in message


def item_check_results(channel):
    results = json.loads((channel / "videos/rain/state.json").read_text()).get("check_results", {})
    return sorted(key for key in results if key.startswith("render["))


def test_item_check_results_are_pruned_for_retired_items_and_removed_checks(channel, scene_pack):
    pack, plan, brief = scene_pack
    add_clip_check(pack)
    start(brief)
    invoke("tick", "rain")
    assert item_check_results(channel) == [
        "render[end]:pack demo/clip-ok/clip",
        "render[intro]:pack demo/clip-ok/clip",
    ]
    plan.write_text("- {id: end, data: {text: end}}\n")
    invoke("tick", "rain")
    assert item_check_results(channel) == ["render[end]:pack demo/clip-ok/clip"]
    manifest = pack / "pack.yaml"
    data = yaml.safe_load(manifest.read_text())
    del data["checks"]["clip-ok"]
    manifest.write_text(yaml.safe_dump(data))
    invoke("tick", "rain")
    assert item_check_results(channel) == []


BOMB = (
    "- &a {id: a, data: {x: [1, 1, 1, 1, 1, 1, 1, 1, 1]}}\n"
    "- &b {id: b, data: {x: [*a, *a, *a, *a, *a, *a, *a, *a, *a]}}\n"
    "- &c {id: c, data: {x: [*b, *b, *b, *b, *b, *b, *b, *b, *b]}}\n"
)


@pytest.mark.parametrize(
    ("contents", "reason"),
    [
        (
            "- {id: intro, data: {text: '" + "x" * (1024 * 1024) + "'}}\n",
            "is larger than 1048576 bytes",
        ),
        ("".join(f"- {{id: s{index}, data: {{}}}}\n" for index in range(1001)), "has more than 1000 items"),
        (BOMB, "YAML anchors and aliases are not allowed"),
    ],
)
def test_foreach_source_limits_size_items_and_aliases(scene_pack, contents, reason):
    pack, plan, brief = scene_pack
    plan.write_text(contents)
    start(brief)
    message = failure("tick", "rain")
    assert "Invalid foreach source 'scene-list' (scenes.yaml):" in message
    assert reason in message
    assert not (pack / "render-log").exists()


@pytest.mark.parametrize(
    ("journal", "official", "message"),
    [
        ("promotion-write", "artifacts/write", "Cannot recover stage 'write' through a symbolic link."),
        (
            "item-promotions/render/intro",
            "artifacts/render/items/intro",
            "Cannot recover stage 'render' item 'intro' through a symbolic link.",
        ),
    ],
)
def test_recovery_through_a_symbolic_link_names_the_stage(
    channel, scene_pack, tmp_path, journal, official, message
):
    _, _, brief = scene_pack
    start(brief)
    invoke("tick", "rain")
    video = channel / "videos/rain"
    (video / ".staging" / journal).mkdir(parents=True)
    target = video / official
    target.rename(tmp_path / "moved")
    target.symlink_to(tmp_path / "moved")
    assert message in failure("tick", "rain")


def test_empty_collection_waits_for_tick_then_assembles(channel, scene_pack):
    pack, plan, brief = scene_pack
    manifest = pack / "pack.yaml"
    data = yaml.safe_load(manifest.read_text())
    del data["checks"]
    data["pipelines"]["scenes"]["stages"][0]["gate"] = "source"
    manifest.write_text(yaml.safe_dump(data))
    plan.write_text("[]\n")
    start(brief)
    assert "Waiting for gate 'source'" in invoke("tick", "rain")
    shown = invoke("gate", "show", "rain", "source").split("Revision: ", 1)[1].splitlines()[0]
    invoke("approve", "rain", "source", shown)
    status = invoke("status", "rain")
    assert "render: pending — 0/0 complete" in status
    assert "assemble: waiting" in status
    assert "is complete" in invoke("tick", "rain")
    assert "render: complete — 0/0 complete" in invoke("status", "rain")
    assert (channel / "videos/rain/artifacts/assemble/final.txt").read_text() == ""
    assert not (pack / "render-log").exists()


@pytest.mark.parametrize("stage", ["render", "assemble"])
def test_interrupted_stage_preserves_inspected_gates_and_dependencies(
    channel, scene_pack, monkeypatch, stage
):
    pack, plan, brief = scene_pack
    add_gate(pack)
    start(brief)
    invoke("tick", "rain")
    accepted = revision()
    invoke("approve", "rain", "scenes", accepted)
    invoke("tick", "rain")
    if stage == "render":
        plan.write_text("- {id: intro, data: {text: changed}}\n")
    else:
        script = pack / "assemble.py"
        script.write_text(script.read_text() + "\n# force a new attempt\n")
    install = Promotion.install

    def interrupt(promotion, candidate):
        if promotion.stage_id == stage:
            raise KeyboardInterrupt
        install(promotion, candidate)

    monkeypatch.setattr(Promotion, "install", interrupt)
    assert "Aborted!" in failure("tick", "rain")
    status = invoke("status", "rain")
    assert f"{stage}: blocked" in status
    assert "Interrupted; run reel tick." in status
    if stage == "render":
        assert "assemble: waiting" in status
        assert "scenes (render): upcoming" in invoke("gate", "show", "rain", "scenes")
    else:
        assert revision() == accepted


def test_returning_gated_item_with_edited_artifact_can_be_retried(channel, scene_pack):
    pack, plan, brief = scene_pack
    original = plan.read_text()
    add_gate(pack)
    start(brief)
    invoke("tick", "rain")
    plan.write_text("- {id: end, data: {text: end}}\n")
    invoke("tick", "rain")
    clip = channel / "videos/rain/artifacts/render/items/intro/clip.txt"
    clip.write_text("edited while retired")
    plan.write_text(original)
    assert "render[intro].clip: modified since promotion" in failure("tick", "rain")
    assert clip.read_text() == "edited while retired"
    assert "scenes (render): upcoming" in invoke("gate", "show", "rain", "scenes")
    assert "Waiting for gate 'scenes'" in invoke("tick", "rain", "--retry-item", "render[intro]")
    assert clip.read_text() == "intro"
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "intro"]


@pytest.mark.parametrize("approved_intro", [False, True])
def test_only_approved_text_items_require_restoring_missing_files(channel, scene_pack, approved_intro):
    pack, plan, brief = scene_pack
    original = plan.read_text()
    add_gate(pack)
    start(brief)
    invoke("tick", "rain")
    if not approved_intro:
        plan.write_text("- {id: end, data: {text: end}}\n")
        invoke("tick", "rain")
    invoke("approve", "rain", "scenes", revision())
    invoke("tick", "rain")
    clip = channel / "videos/rain/artifacts/render/items/intro/clip.txt"
    clip.unlink()
    plan.write_text(original)
    if approved_intro:
        assert "missing. Restore the approved artifact" in failure("tick", "rain")
    else:
        assert "Waiting for gate 'scenes'" in invoke("tick", "rain")
        assert clip.read_text() == "intro"


def test_returning_item_keeps_fresh_budget_past_an_earlier_failure(channel, scene_pack):
    pack, plan, brief = scene_pack
    original = plan.read_text()
    start(brief)
    (channel / "channel.yaml").write_text("max_retries: 0\n")
    end = pack / "fail-end"
    end.touch()
    assert "render[end]: failed" in failure("tick", "rain")
    plan.write_text(original.splitlines(keepends=True)[0])
    invoke("tick", "rain")
    plan.write_text("- {id: middle, data: {text: middle}}\n" + original)
    middle = pack / "fail-middle"
    middle.touch()
    assert "render[middle]: failed" in failure("tick", "rain")
    end.unlink()
    middle.unlink()
    invoke("tick", "rain", "--retry-item", "render[middle]")
    assert (channel / "videos/rain/artifacts/assemble/final.txt").read_text() == "middle intro end"


def test_invalid_item_selection_leaves_foreach_membership_unchanged(channel, scene_pack):
    pack, plan, brief = scene_pack
    add_clip_check(pack)
    start(brief)
    invoke("tick", "rain")
    plan.write_text("- {id: end, data: {text: end}}\n")
    assert "item is absent" in failure("tick", "rain", "--retry-item", "render[intro]")
    state = VideoState.load(channel / "videos/rain")
    assert state.stages["render"].active_items == ["intro", "end"]


def test_interrupted_item_with_exhausted_budget_becomes_failed(channel, scene_pack, monkeypatch):
    pack, _, brief = scene_pack
    start(brief)
    fault = pack / "fail-intro"
    fault.touch()
    assert "render[intro]: failed" in failure("tick", "rain")
    fault.unlink()
    install = Promotion.install

    def interrupt(promotion, candidate):
        if promotion.item == "intro":
            raise KeyboardInterrupt
        install(promotion, candidate)

    monkeypatch.setattr(Promotion, "install", interrupt)
    assert "Aborted!" in failure("tick", "rain")
    (channel / "channel.yaml").write_text("max_retries: 0\n")
    message = failure("tick", "rain")
    assert "retries exhausted (1/1): The previous attempt was interrupted." in message
    state = VideoState.load(channel / "videos/rain")
    assert state.stages["render"].items["intro"].status == "failed"
