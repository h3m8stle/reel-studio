import json
import re
import shutil
from hashlib import sha256
from html import unescape
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import approve_positioning, replacement_positioning, set_max_retries
from test_long_pipeline import LongAdapter, mock_long_raster
from test_media import git
from test_science_shorts import NARRATION, SCRIPT
from test_short_scenes import SceneAdapter, invoke, mock_short_raster, voiced_take
from test_short_scenes import attempts as attempts
from test_short_scenes import muxes as muxes
from test_video_review import defect

from reel import pack as pack_module
from reel.agents import AGENT_ADAPTERS
from reel.artifacts import Promotion
from reel.channel import ReelError
from reel.video import VideoState

SCENES = ["scene-001", "scene-002", "scene-003"]
ORIGINAL_COLORS = ["#ff0000", "#00ff00", "#0000ff"]
OWNER_COLORS = ["#ff0000", "#0088ff", "#0000ff"]
CAPTIONS = ["Vì sao ly lạnh bị ướt?", "Hơi nước trong\nkhông khí gặp lạnh.", "Nước ngưng tụ\nthành giọt."]


@pytest.fixture(params=["short", "long"])
def storyboard_video(channel, tmp_path, monkeypatch, request):
    video_format = "short" if request.param == "diagnostic" else request.param
    pipeline = f"{video_format}-storyboard"
    dossier = (channel / "g1/positioning.yaml").read_text()
    approve_positioning(
        channel,
        CliRunner(),
        dossier.replace("English", "Vietnamese")
        .replace("[short]", "[short, long]")
        .replace("YouTube Shorts", "YouTube"),
    )
    invoke("pack", "add", "science-shorts")
    if request.param == "diagnostic":
        configure_storyboard_diagnostics(channel)
    if video_format == "long":
        # Keep the Long stages and landscape framing, but encode the same three
        # short scenes as the Short. The existing Long suite covers real duration bounds.
        pack = channel / "packs/science-shorts"
        profile = pack / "long_format.py"
        profile.write_text(profile.read_text().replace("min_take_seconds=150", "min_take_seconds=6"))
        manifest = pack / "pack.yaml"
        config = yaml.safe_load(manifest.read_text())
        config["checks"]["long-final-duration"]["builtin"]["min_seconds"] = 6
        manifest.write_text(yaml.safe_dump(config))
        adapter = LongAdapter()
        adapter.scaled_take = True
        mock_long_raster(tmp_path, monkeypatch)
    else:
        adapter = SceneAdapter()
        mock_short_raster(tmp_path, monkeypatch)

    adapter.script = SCRIPT.replace("A cold glass can collect water from the air.", NARRATION)
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    monkeypatch.setenv("REEL_RECORDINGS", str(tmp_path))
    brief = tmp_path / "brief.md"
    brief.write_text("Why is the glass wet?")
    video = channel / "videos/dew"
    invoke("new", video.name, "--pipeline", f"science-shorts.{pipeline}", "--brief", str(brief))
    assert "Waiting for gate 'g2'" in invoke("tick", video.name)
    g2 = gate_revision(video, "g2", "script")
    invoke("approve", video.name, "g2", g2)
    voiced_take(video, tmp_path, monkeypatch, pipeline=pipeline)
    assert "Waiting for gate 'style'" in invoke("tick", video.name)
    style = gate_revision(video, "style", "style")
    invoke("approve", video.name, "style", style)
    return video, adapter, g2, style


def gate_revision(video, gate, stage, status="waiting"):
    shown = invoke("gate", "show", video.name, gate, "--no-content")
    assert f"{gate} ({stage}): {status}" in shown
    return shown.split("Revision: ", 1)[1].splitlines()[0]


@pytest.mark.parametrize("storyboard_video", ["long"], indirect=True)
def test_completed_long_keeps_g3_across_short_pack_update(storyboard_video, tmp_path, monkeypatch):
    video, adapter, *_ = storyboard_video
    installed = video.parents[1] / "packs/science-shorts"
    previous = installed / "pack.yaml"
    previous_pack = yaml.safe_load(previous.read_text())
    del previous_pack["pipelines"]["short-storyboard"]
    previous.write_text(yaml.safe_dump(previous_pack))
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    invoke("approve", video.name, "storyboard", gate_revision(video, "storyboard", "collect-scenes"))
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    revision = gate_revision(video, "g3", "final")
    invoke("approve", video.name, "g3", revision)
    before = invoke("status", video.name)
    calls = list(adapter.calls)

    kit_source = Path(__file__).resolve().parents[1] / "src/reel/packs/science-shorts"
    kit = tmp_path / "kit"
    # Retain the scaled Long test limits, but install the current Short recipes
    # and shared code from the kit, not an invented edit to a Short-only file.
    update = kit / "science-shorts"
    shutil.copytree(kit_source, update, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(installed / "long_format.py", update / "long_format.py")
    manifest = update / "pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    pack["checks"]["long-final-duration"]["builtin"]["min_seconds"] = 6
    manifest.write_text(yaml.safe_dump(pack))
    monkeypatch.setattr(pack_module, "kit_packs_dir", lambda: kit)
    assert "Updated pack 'science-shorts'" in invoke("pack", "update", "science-shorts", "--force")
    assert invoke("status", video.name) == before
    assert gate_revision(video, "g3", "final", "approved") == revision
    assert "is complete" in invoke("tick", video.name)
    assert adapter.calls == calls


def test_212_preserves_fingerprinted_long_pack_contract():
    # Frozen from the pre-#212 kit (89da8b2), independent of checkout history.
    root = Path(__file__).resolve().parents[1] / "src/reel/packs/science-shorts"
    pack = yaml.safe_load((root / "pack.yaml").read_text())
    profiles = {name: pack["pipelines"][name] for name in ("long", "long-storyboard")}
    checks = {name: check for name, check in pack["checks"].items() if name.startswith("long-")}
    names = {
        file
        for profile in profiles.values()
        for stage in profile["stages"]
        for file in (*stage.get("uses", []), *([stage["prompt"]] if "prompt" in stage else []))
    }
    names.update(file for check in checks.values() for file in check.get("uses", []))
    digest = {file: sha256((root / file).read_bytes()).hexdigest() for file in names}
    snapshot = json.dumps([profiles, checks, digest], sort_keys=True).encode()
    assert sha256(snapshot).hexdigest() == "e5a0439678d76fdb2361dd1973b88034ecb90603424d84c9b3a4df027b2909c4"


def assert_storyboard(board, colors):
    items = json.loads((board / "render.json").read_bytes())
    assert [item["id"] for item in items] == SCENES
    preview = (board / "storyboard.html").read_text()
    cards = re.findall(r"<li\b[^>]*>(.*?)</li>", preview, flags=re.DOTALL)
    assert len(cards) == len(SCENES)
    start = 0
    for item, card, caption, color in zip(items, cards, CAPTIONS, colors, strict=True):
        data = item["data"]
        end = start + data["frames"]
        assert f"<h2>{item['id']}</h2>" in card
        assert f"(frames {start}–{end})" in card
        assert f"(frames {start + data['on']}–{start + data['off']})" in card
        assert caption in unescape(card)
        assert data["caption"] == caption
        assert data["layers"][0][0] == color
        assert re.findall(r'<path fill="([^"]+)" d="([^"]+)"', card) == [
            tuple(layer) for layer in data["layers"]
        ]
        start = end
    assert start == 180
    return items


@pytest.mark.parametrize("storyboard_video", ["short"], indirect=True)
def test_short_storyboard_rejects_unapproved_timing_before_promotion(storyboard_video):
    video, _, _, style = storyboard_video
    artifacts = video / "artifacts"
    board = artifacts / "collect-scenes"
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    prior = {name: (board / name).read_bytes() for name in ("render.json", "storyboard.html")}

    timing = artifacts / "prepare-scenes/timing.json"
    approved = timing.read_bytes()
    timing.write_bytes(approved + b"\n")  # Identical JSON, different approved bytes.
    error = invoke("tick", video.name, success=False)
    assert "Stage 'collect-scenes' failed" in error
    assert "Scene timing differs from the approved caption plan." in error
    for name, contents in prior.items():
        assert (board / name).read_bytes() == contents
    assert not (artifacts / "render").exists()
    assert gate_revision(video, "style", "style", "approved") == style


def test_short_storyboard_media_rules_for_new_and_existing_videos(channel, tmp_path):
    invoke("pack", "add", "science-shorts")
    brief = tmp_path / "brief.md"
    brief.write_text("Why is the glass wet?")
    invoke("new", "fresh", "--pipeline", "science-shorts.short-storyboard", "--brief", str(brief))
    fresh = channel / "videos/fresh"
    media = {
        "artifacts/style/presentation.json",
        "artifacts/collect-scenes/storyboard.html",
        "artifacts/extract/speech.json",
    }
    render_list = "artifacts/collect-scenes/render.json"
    assert set(git(fresh, "check-ignore", "--", *sorted(media), render_list).splitlines()) == media

    invoke("new", "legacy", "--pipeline", "science-shorts.short-storyboard", "--brief", str(brief))
    legacy = channel / "videos/legacy"
    ignore = legacy / ".gitignore"
    previous = "".join(
        line for line in ignore.read_text().splitlines(keepends=True) if line[1:-1] not in media
    )
    previous += "/owner-notes/\n"
    ignore.write_text(previous)
    for path in (*media, render_list):
        artifact = legacy / path
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_text("existing artifact")
    html = "artifacts/collect-scenes/storyboard.html"
    git(legacy, "add", "--", html)

    # Apply the documented append-only migration; ignored files already staged
    # in the channel still need to be removed from the index.
    with ignore.open("a") as rules:
        rules.writelines(f"/{path}\n" for path in sorted(media))
    git(legacy, "rm", "--cached", "--", html)
    assert ignore.read_text().startswith(previous)
    assert set(git(legacy, "check-ignore", "--", *sorted(media), render_list).splitlines()) == media
    git(legacy, "add", "--", "artifacts")
    assert git(legacy, "ls-files", "--", "artifacts").splitlines() == [render_list]
    assert (legacy / html).read_text() == "existing artifact"


def configure_storyboard_diagnostics(channel):
    manifest = channel / "packs/science-shorts/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    stages = pack["pipelines"]["short-storyboard"]["stages"]
    board = next(stage for stage in stages if stage.get("gate") == "storyboard")
    for output in board["produces"].values():
        output["media"] = True
    board["produces"]["report"] = {"path": "report.txt", "media": True, "diagnostic": True}
    collector = manifest.parent / board["command"][-1]
    with collector.open("a") as script:
        script.write('\n(staging / "report.txt").write_text("checked")\n')
    # Unlike the bundled foreach renderer, a direct consumer accepts media.
    stages[stages.index(board) + 1 :] = [
        {
            "id": "consume",
            "executor": "command",
            "needs": ["render-list"],
            "command": ["sh", "-c", 'echo ran > "$REEL_STAGING/result"'],
            "produces": {"result": {"path": "result"}},
        }
    ]
    manifest.write_text(yaml.safe_dump(pack))


@pytest.mark.parametrize("storyboard_video", ["diagnostic"], indirect=True)
def test_diagnostics_cannot_bypass_storyboard_approval(storyboard_video):
    video, *_ = storyboard_video
    board = video / "artifacts/collect-scenes"
    result = video / "artifacts/consume/result"
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    revision = gate_revision(video, "storyboard", "collect-scenes")
    assert (board / "report.txt").read_text() == "checked"
    for name in ("render.json", "storyboard.html", "report.txt"):
        path = board / name
        original = path.read_bytes()
        path.write_bytes(original + b"edited")
        invoke("approve", video.name, "storyboard", revision, success=False)
        path.write_bytes(original)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert not result.exists()
    invoke("approve", video.name, "storyboard", revision)
    assert "is complete" in invoke("tick", video.name)
    assert result.read_text().strip() == "ran"


@pytest.mark.parametrize("storyboard_video", ["diagnostic"], indirect=True)
@pytest.mark.parametrize("edited", ["report.txt", "render.json", "storyboard.html"])
def test_mixed_storyboard_waits_for_whole_pair_rejection(storyboard_video, edited):
    video, adapter, *_ = storyboard_video
    board = video / "artifacts/collect-scenes"
    result = video / "artifacts/consume/result"
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    initial = gate_revision(video, "storyboard", "collect-scenes")
    path = board / edited
    original = path.read_bytes()
    path.write_bytes(b"edited")

    shown = invoke("gate", "show", video.name, "storyboard")
    assert "storyboard (collect-scenes): waiting" in shown
    assert "same promotion" in shown
    assert "report: " not in shown
    rejection = shown.split("Revision: ", 1)[1].splitlines()[0]
    assert rejection != initial
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert path.read_bytes() == b"edited"
    assert not result.exists()
    assert "nothing to approve" in invoke("approve", video.name, "storyboard", rejection, success=False)
    note = ("--note", "Regenerate the entire storyboard.")
    invoke("reject", video.name, "storyboard", rejection, "--item", "draw[scene-002]", *note, success=False)
    invoke("reject", video.name, "storyboard", rejection, *note)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert path.read_bytes() == original
    assert adapter.drawn == SCENES
    fresh = gate_revision(video, "storyboard", "collect-scenes")
    assert fresh not in (initial, rejection)
    invoke("approve", video.name, "storyboard", initial, success=False)
    invoke("reject", video.name, "storyboard", fresh, *note, success=False)
    assert not result.exists()
    invoke("approve", video.name, "storyboard", fresh)
    assert "is complete" in invoke("tick", video.name)
    assert result.read_text().strip() == "ran"


@pytest.mark.parametrize("storyboard_video", ["diagnostic"], indirect=True)
def test_new_storyboard_producer_regenerates_without_rejecting_stale_pair(channel, storyboard_video):
    video, *_ = storyboard_video
    invoke("tick", video.name)
    report = video / "artifacts/collect-scenes/report.txt"
    report.write_text("edited")
    collector = channel / "packs/science-shorts/short_preview.py"
    with collector.open("a") as script:
        script.write('\n(staging / "report.txt").write_text("new producer")\n')
    shown = invoke("gate", "show", video.name, "storyboard")
    assert "Revision: " not in shown
    for inspection in (shown, invoke("status", video.name)):
        assert "storyboard (collect-scenes): upcoming" in inspection
        assert "report.txt" not in inspection
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert report.read_text() == "new producer"
    assert str(report) in invoke("gate", "show", video.name, "storyboard")
    assert str(report) in invoke("status", video.name)
    assert not (video / "artifacts/consume").exists()
    revision = gate_revision(video, "storyboard", "collect-scenes")
    invoke("approve", video.name, "storyboard", revision)
    assert "is complete" in invoke("tick", video.name)
    assert (video / "artifacts/consume/result").read_text().strip() == "ran"


def test_storyboard_repairs_wait_for_approval_before_render(storyboard_video, attempts, muxes):
    video, adapter, g2, style = storyboard_video
    artifacts = video / "artifacts"
    board = artifacts / "collect-scenes"
    final = artifacts / "final/final.mp4"
    target = "draw[scene-002]"
    note = ("--note", "Use a blue image.")

    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    initial = gate_revision(video, "storyboard", "collect-scenes")
    original = assert_storyboard(board, ORIGINAL_COLORS)
    assert adapter.drawn == SCENES
    assert not attempts.exists()
    assert not muxes.exists()
    assert not (artifacts / "render").exists()

    # Neither the preview nor the render timing may be edited under an old revision.
    preview = board / "storyboard.html"
    preview_bytes = preview.read_bytes()
    preview.write_bytes(preview_bytes.replace(b"</main>", b"<p>Unreviewed edit.</p></main>"))
    assert b"Unreviewed edit." in preview.read_bytes()
    invoke("approve", video.name, "storyboard", initial, success=False)
    preview.write_bytes(preview_bytes)
    render_list = board / "render.json"
    render_bytes = render_list.read_bytes()
    changed_timing = json.loads(render_bytes)
    changed_timing[0]["data"]["off"] -= 1
    render_list.write_text(json.dumps(changed_timing))
    invoke("approve", video.name, "storyboard", initial, success=False)
    render_list.write_bytes(render_bytes)

    invoke("reject", video.name, "storyboard", "0" * 64, "--item", target, *note, success=False)
    invoke("reject", video.name, "storyboard", initial, "--item", "draw[scene-999]", *note, success=False)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert gate_revision(video, "storyboard", "collect-scenes") == initial
    assert adapter.drawn == SCENES

    invoke("reject", video.name, "storyboard", initial, "--item", target, *note)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    corrected = gate_revision(video, "storyboard", "collect-scenes")
    assert corrected != initial
    after_owner = assert_storyboard(board, OWNER_COLORS)
    assert [after_owner[i] for i in (0, 2)] == [original[i] for i in (0, 2)]
    assert adapter.drawn == [*SCENES, "scene-002"]
    invoke("approve", video.name, "storyboard", initial, success=False)
    assert not attempts.exists()
    assert not muxes.exists()

    # The first final review may fix another drawing, but must stop before any
    # new render or mux until the owner approves the changed storyboard.
    problem = defect(target="draw[scene-001]")
    problem["suggestion"] = "Use a yellow image."
    adapter.judge.defects = lambda number: [dict(problem, status="open" if number == 1 else "resolved")]
    invoke("approve", video.name, "storyboard", corrected)
    # Tampering after approval must not render the substituted drawing.
    drawing = artifacts / "draw/items/scene-003/drawing.json"
    drawing.write_text(drawing.read_text().replace("#0000ff", "#ffffff"))
    assert "modified since promotion" in invoke("tick", video.name, success=False)
    assert not attempts.exists()
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name, "--retry-item", "draw[scene-003]")
    repaired = gate_revision(video, "storyboard", "collect-scenes")
    assert repaired not in (initial, corrected)
    final_colors = ["#ffff00", *OWNER_COLORS[1:]]
    after_g3 = assert_storyboard(board, final_colors)
    assert after_g3[1:] == after_owner[1:]
    history = VideoState.load(video).gates["storyboard"].approval_history
    assert [approval.revision for approval in history] == [corrected]
    assert adapter.drawn == [*SCENES, "scene-002", "scene-003", "scene-001"]
    assert len(adapter.judge.calls) == 1
    assert attempts.read_text().splitlines() == OWNER_COLORS
    assert muxes.read_text().splitlines() == ["final.mp4"]
    invoke("approve", video.name, "storyboard", corrected, success=False)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert attempts.read_text().splitlines() == OWNER_COLORS
    assert muxes.read_text().splitlines() == ["final.mp4"]

    channel = video.parents[1]
    positioning = approve_positioning(channel, CliRunner(), replacement_positioning(channel))
    invoke("g1", "switch", video.name, positioning, "--return-to", "storyboard")
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    reopened = gate_revision(video, "storyboard", "collect-scenes")
    assert reopened != repaired
    assert attempts.read_text().splitlines() == OWNER_COLORS
    invoke("approve", video.name, "storyboard", reopened)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert "Cross-review: clear" in invoke("gate", "show", video.name, "g3")
    assert len(adapter.judge.calls) == 2
    assert attempts.read_text().splitlines() == [*OWNER_COLORS, "#ffff00"]
    assert muxes.read_text().splitlines() == ["final.mp4", "final.mp4"]
    invoke("approve", video.name, "g3", gate_revision(video, "g3", "final"))
    assert "is complete" in invoke("tick", video.name)
    assert final.is_file()
    assert gate_revision(video, "g2", "script", "approved") == g2
    assert gate_revision(video, "style", "style", "approved") == style
    assert gate_revision(video, "storyboard", "collect-scenes", "approved") == reopened
    if yaml.safe_load((video / "video.yaml").read_text())["pipeline"] == "science-shorts.short-storyboard":
        # The ignored preview is missing after a clone, but its retained
        # render list and reconstructed approval still match exactly.
        contents = preview.read_bytes()
        preview.unlink()
        assert "is complete" in invoke("tick", video.name)
        assert preview.read_bytes() == contents
        assert gate_revision(video, "storyboard", "collect-scenes", "approved") == reopened
        assert attempts.read_text().splitlines() == [*OWNER_COLORS, "#ffff00"]


def test_storyboard_allows_g3_rejection_when_redraw_exhausts(storyboard_video, attempts):
    video, adapter, _, _ = storyboard_video
    channel = video.parents[1]
    previous = VideoState.load(video).g1_revision
    positioning = approve_positioning(channel, CliRunner(), replacement_positioning(channel))
    invoke("g1", "switch", video.name, positioning, "--return-to", "storyboard")
    set_max_retries(channel, 0)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    invoke("approve", video.name, "storyboard", gate_revision(video, "storyboard", "collect-scenes"))
    run = adapter.run
    problem = defect(target="draw[scene-001]")
    problem["suggestion"] = "Use a yellow image."
    adapter.judge.defects = lambda _: [problem]

    def fail_redraw(model, prompt, work, log, lock_fd, *, images=()):
        if model == "gpt-6.2-sol" and "Use a yellow image." in prompt:
            return 7
        return run(model, prompt, work, log, lock_fd, images=images)

    adapter.run = fail_redraw
    assert "exited with status 7" in invoke("tick", video.name, success=False)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert "repair_failed" in invoke("gate", "show", video.name, "g3")
    # Switching G1 again must not deadlock the reopened storyboard on the stopped redraw.
    invoke("g1", "switch", video.name, previous, "--return-to", "storyboard")
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    blocked = gate_revision(video, "g3", "final")
    invoke("reject", video.name, "g3", blocked, "--note", "Retry the drawing repair.")
    adapter.run = run
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert attempts.read_text().splitlines() == ORIGINAL_COLORS


def test_reopened_storyboard_precedes_stopped_downstream_repair(storyboard_video, attempts, monkeypatch):
    video, adapter, _, _ = storyboard_video
    channel = video.parents[1]
    set_max_retries(channel, 0)
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    invoke("approve", video.name, "storyboard", gate_revision(video, "storyboard", "collect-scenes"))
    problem = defect(target="draw[scene-001]")
    problem["suggestion"] = "Use a yellow image."
    adapter.judge.defects = lambda _: [problem]
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    invoke("approve", video.name, "storyboard", gate_revision(video, "storyboard", "collect-scenes"))

    install = Promotion.install

    def fail_repaired_render(promotion, candidate):
        if promotion.stage_id == "render" and promotion.item == "scene-001":
            raise ReelError("Could not promote the repaired clip.")
        return install(promotion, candidate)

    monkeypatch.setattr(Promotion, "install", fail_repaired_render)
    assert "Could not promote the repaired clip." in invoke("tick", video.name, success=False)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    positioning = approve_positioning(channel, CliRunner(), replacement_positioning(channel))
    invoke("g1", "switch", video.name, positioning, "--return-to", "storyboard")
    assert "Waiting for gate 'storyboard'" in invoke("tick", video.name)
    assert adapter.drawn == [*SCENES, "scene-001"]
    invoke("approve", video.name, "storyboard", gate_revision(video, "storyboard", "collect-scenes"))
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    assert "repair_failed" in invoke("gate", "show", video.name, "g3")
    assert attempts.read_text().splitlines() == [*ORIGINAL_COLORS, "#ffff00"]
