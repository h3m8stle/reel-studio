import io
import json
import re
from pathlib import Path

import click.utils
import pytest
import yaml
from click.testing import CliRunner

from reel import video as video_module
from reel.agents import AGENT_ADAPTERS
from reel.cli import main

SCENES = "- {id: intro, data: {text: intro}}\n- {id: end, data: {text: end}}\n"


class RecordingAdapter:
    """A stand-in agent. Each stage uses its own id as model name."""

    def __init__(self, video: Path):
        self.video = video
        self.runs: list[dict] = []
        self.tamper = None

    def run(self, model, prompt, work, log, lock_fd):
        context = json.loads(
            prompt.split("Stage context (JSON):\n", 1)[1].split("\n\nChannel identity", 1)[0]
        )
        run = {"model": model, "context": context, "prompt": prompt, "work": work}
        self.runs.append(run)
        if "item" in context:
            run["item"] = json.loads(Path(context["item"]).read_text())
        if self.tamper is not None:
            self.tamper(self.video, run)
        if model == "draft":
            (work / "draft.md").write_text(f"draft {run['item']['data']['text']}\n")
        elif model == "note":
            (work / "notes.md").write_text("notes\n")
        else:
            manifest = json.loads(Path(context["collections"]["draft"]).read_text())
            run["manifest"] = manifest
            drafts = [Path(entry["path"]).read_text().strip() for entry in manifest["items"]]
            (work / "final.md").write_text(" | ".join(drafts) + "\n")
        return 0


WRITE = {
    "id": "write",
    "executor": "command",
    "command": ["sh", "-c", 'cp scenes.yaml "$REEL_STAGING/scenes.yaml"'],
    "uses": ["scenes.yaml"],
    "produces": {"scene-list": {"path": "scenes.yaml"}},
}
DRAFT = {
    "id": "draft",
    "executor": "agent",
    "agent": "codex",
    "model": "draft",
    "prompt": "draft.md",
    "foreach": {"artifact": "scene-list", "format": "yaml"},
    "produces": {"draft": {"path": "draft.md"}},
}
ASSEMBLE = {
    "id": "assemble",
    "executor": "agent",
    "agent": "codex",
    "model": "assemble",
    "prompt": "final.md",
    "needs_collections": ["draft"],
    "produces": {"final": {"path": "final.md"}},
}
RENDER = {
    "id": "render",
    "executor": "command",
    "command": ["python3", "render.py"],
    "uses": ["render.py"],
    "foreach": {"artifact": "scene-list", "format": "yaml"},
    "produces": {"clip": {"path": "clip.bin", "media": True}},
}
NOTE = {
    "id": "note",
    "executor": "agent",
    "agent": "codex",
    "model": "note",
    "prompt": "final.md",
    "needs": ["scene-list"],
    "produces": {"notes": {"path": "notes.md"}},
}


def start_scenes(channel, tmp_path, monkeypatch, stages):
    pack = channel / "packs/demo"
    (pack / "scenes.yaml").write_text(SCENES)
    (pack / "draft.md").write_text("Draft one scene.\n")
    (pack / "final.md").write_text("Join the drafts.\n")
    (pack / "render.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "item = json.loads(Path(os.environ['REEL_ITEM']).read_text())\n"
        "with Path('render-log').open('a') as log: log.write(item['id'] + '\\n')\n"
        "(Path(os.environ['REEL_STAGING']) / 'clip.bin').write_text(item['data']['text'])\n"
    )
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"scenes": {"stages": stages}}}))
    brief = tmp_path / "brief.md"
    brief.write_text("Test scenes.")
    video = channel / "videos/rain"
    adapter = RecordingAdapter(video)
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    result = CliRunner().invoke(main, ["new", "rain", "--pipeline", "demo.scenes", "--brief", str(brief)])
    assert result.exit_code == 0, result.output
    return pack, video, adapter


@pytest.fixture
def agent_scenes(channel, tmp_path, monkeypatch):
    return start_scenes(channel, tmp_path, monkeypatch, [WRITE, DRAFT, ASSEMBLE])


@pytest.fixture
def media_scenes(channel, tmp_path, monkeypatch):
    return start_scenes(channel, tmp_path, monkeypatch, [WRITE, RENDER, NOTE])


def tick(*args):
    return CliRunner().invoke(main, ["tick", "rain", *args])


def test_tick_reports_stage_and_item_progress_without_changing_stdout(agent_scenes):
    pack, _, _ = agent_scenes
    result = tick()
    assert result.exit_code == 0, result.output
    assert result.stdout == "Video 'rain' is complete.\n"
    assert re.sub(r"\(\d+\.\d{2}s\)", "(elapsed)", result.stderr).splitlines() == [
        "Starting write",
        "Finished write (elapsed)",
        "Starting draft[intro] 1/2",
        "Finished draft[intro] 1/2 (elapsed)",
        "Starting draft[end] 2/2",
        "Finished draft[end] 2/2 (elapsed)",
        "Starting assemble",
        "Finished assemble (elapsed)",
    ]

    unchanged = tick()
    assert unchanged.exit_code == 0, unchanged.output
    assert unchanged.stdout == result.stdout
    assert unchanged.stderr == ""

    (pack / "scenes.yaml").write_text(SCENES.replace("text: end", "text: finale"))
    changed = tick()
    assert changed.exit_code == 0, changed.output
    assert [line for line in changed.stderr.splitlines() if line.startswith("Starting ")] == [
        "Starting write",
        "Starting draft[end] 2/2",
        "Starting assemble",
    ]


class BrokenPipe(io.StringIO):
    def flush(self):
        raise BrokenPipeError("lost stderr reader")


@pytest.mark.parametrize("closed", [False, True], ids=["broken-pipe", "closed-stderr"])
def test_tick_keeps_promoted_results_when_progress_stderr_fails(agent_scenes, monkeypatch, closed):
    _, video, adapter = agent_scenes
    stderr = io.StringIO() if closed else BrokenPipe()
    if closed:
        stderr.close()
    writes = []

    def failing_stderr():
        writes.append(True)
        return stderr

    with monkeypatch.context() as patch:
        patch.setattr(click.utils, "_default_text_stderr", failing_stderr)
        result = tick()

    assert result.exit_code == 0, result.output
    assert result.stdout == "Video 'rain' is complete.\n"
    assert len(writes) == 8
    assert (video / "artifacts/assemble/final.md").read_text() == "draft intro | draft end\n"

    unchanged = tick()
    assert unchanged.exit_code == 0, unchanged.output
    assert unchanged.stderr == ""
    assert [run["model"] for run in adapter.runs] == ["draft", "draft", "assemble"]


def test_agent_stage_gets_its_item_and_collections_in_the_prompt(agent_scenes):
    _, video, adapter = agent_scenes
    result = tick()
    assert result.exit_code == 0, result.output
    assert [run["model"] for run in adapter.runs] == ["draft", "draft", "assemble"]
    intro, end, assemble = adapter.runs
    assert intro["item"] == {"id": "intro", "data": {"text": "intro"}}
    assert end["item"] == {"id": "end", "data": {"text": "end"}}
    # The item carries the scene; the foreach source is not handed over whole.
    assert "collections" not in intro["context"]
    assert intro["context"]["inputs"] == {}
    assert intro["context"]["outputs"] == {"draft": "draft.md"}
    # The consumer gets a manifest in source order, and no item.
    assert "item" not in assemble["context"]
    assert [entry["id"] for entry in assemble["manifest"]["items"]] == ["intro", "end"]
    assert [Path(entry["path"]) for entry in assemble["manifest"]["items"]] == [
        video / "artifacts/draft/items/intro/draft.md",
        video / "artifacts/draft/items/end/draft.md",
    ]
    assert (video / "artifacts/assemble/final.md").read_text() == "draft intro | draft end\n"


def test_agent_foreach_reruns_only_the_changed_item_and_its_consumer(agent_scenes):
    pack, video, adapter = agent_scenes
    assert tick().exit_code == 0
    (pack / "scenes.yaml").write_text(SCENES.replace("text: end", "text: finale"))
    result = tick()
    assert result.exit_code == 0, result.output
    assert [run.get("item", {}).get("id", "assemble") for run in adapter.runs] == [
        "intro",
        "end",
        "assemble",
        "end",
        "assemble",
    ]
    assert (video / "artifacts/assemble/final.md").read_text() == "draft intro | draft finale\n"


def test_agent_foreach_run_restores_a_tampered_source_artifact(agent_scenes):
    # The guard (#53) already covers every stage's own artifact. A foreach
    # agent must not rewrite the scene list its own items come from.
    _, video, adapter = agent_scenes
    source = video / "artifacts/write/scenes.yaml"

    def rewrite_source(video, run):
        source.write_text("- {id: injected, data: {text: injected}}\n")

    adapter.tamper = rewrite_source
    result = tick()
    assert result.exit_code == 1
    assert re.search(r"^Failed draft\[intro\] 1/2 \(\d+\.\d{2}s\)$", result.stderr, re.MULTILINE)
    assert "draft[intro]: failed" in result.output
    assert "changed official artifacts: artifacts/write/scenes.yaml" in result.output
    assert source.read_text() == SCENES
    assert not (video / "artifacts/draft/items/intro").exists()


def test_each_agent_run_lists_the_artifacts_to_guard_when_it_starts(agent_scenes, monkeypatch):
    _, video, adapter = agent_scenes
    listed = []
    original = video_module.guarded_artifacts

    def record(pipeline, video, known):
        listed.append({artifact.path for artifact in original(pipeline, video, known)})
        return original(pipeline, video, known)

    monkeypatch.setattr(video_module, "guarded_artifacts", record)
    assert tick().exit_code == 0
    # One list per agent run. It grows with the items the tick has reached, and
    # includes the running item's own path so an agent cannot create it early.
    assert len(listed) == len(adapter.runs) == 3
    intro, end = "artifacts/draft/items/intro/draft.md", "artifacts/draft/items/end/draft.md"
    assert intro in listed[0]
    assert end not in listed[0]
    assert {intro, end} <= listed[1]
    assert {intro, end} <= listed[2]


def test_agent_foreach_run_restores_a_tampered_brief(agent_scenes):
    _, video, adapter = agent_scenes
    brief = video / "brief.md"
    adapter.tamper = lambda video, run: brief.write_text("rewritten")
    result = tick()
    assert result.exit_code == 1
    assert "changed official artifacts: brief.md" in result.output
    assert brief.read_text() == "Test scenes."


# The guard must also cover `artifacts/<stage>/items/<id>/`, where a foreach
# stage keeps its output. Without it a sibling item could be rewritten by an
# agent with no one the wiser (#20).
def edit_sibling_item(video, run):
    if run.get("item", {}).get("id") == "end":
        (video / "artifacts/draft/items/intro/draft.md").write_text("tampered\n")


def delete_sibling_item(video, run):
    if run.get("item", {}).get("id") == "end":
        (video / "artifacts/draft/items/intro/draft.md").unlink()


def edit_item_from_consumer(video, run):
    if run["model"] == "assemble":
        (video / "artifacts/draft/items/end/draft.md").write_text("tampered\n")


@pytest.mark.parametrize(
    ("tamper", "stage", "item"),
    [
        (edit_sibling_item, "draft", "end"),
        (delete_sibling_item, "draft", "end"),
        (edit_item_from_consumer, "assemble", None),
    ],
)
def test_agent_cannot_change_a_text_item_it_was_only_allowed_to_read(agent_scenes, tamper, stage, item):
    _, video, adapter = agent_scenes
    adapter.tamper = tamper
    result = tick()
    assert result.exit_code == 1, result.output
    label = f"{stage}[{item}]" if item else f"Stage '{stage}'"
    assert f"{label}: failed" in result.output or f"{label} failed" in result.output
    assert "changed official artifacts: artifacts/draft/items/" in result.output
    assert "Text artifacts were restored." in result.output
    assert (video / "artifacts/draft/items/intro/draft.md").read_text() == "draft intro\n"
    # A clean run afterwards finishes the failed stage from the restored items.
    adapter.tamper = None
    assert tick().exit_code == 0
    assert (video / "artifacts/draft/items/end/draft.md").read_text() == "draft end\n"
    assert (video / "artifacts/assemble/final.md").read_text() == "draft intro | draft end\n"


def test_interrupted_agent_run_restores_a_tampered_item_on_the_next_tick(agent_scenes):
    _, video, adapter = agent_scenes
    intro = video / "artifacts/draft/items/intro/draft.md"

    def tamper_then_interrupt(video, run):
        if run.get("item", {}).get("id") == "end":
            intro.write_text("tampered\n")
            raise KeyboardInterrupt

    adapter.tamper = tamper_then_interrupt
    assert "Aborted!" in tick().output
    assert intro.read_text() == "tampered\n"
    adapter.tamper = None
    assert tick().exit_code == 0
    assert intro.read_text() == "draft intro\n"
    assert (video / "artifacts/assemble/final.md").read_text() == "draft intro | draft end\n"


def test_agent_edit_to_a_media_item_reruns_only_that_item(media_scenes):
    pack, video, adapter = media_scenes
    clip = video / "artifacts/render/items/intro/clip.bin"

    adapter.tamper = lambda video, run: clip.write_text("tampered")
    result = tick()
    assert result.exit_code == 1, result.output
    assert "changed official artifacts: artifacts/render/items/intro/clip.bin" in result.output
    assert "Stages whose media changed run again." in result.output
    status = CliRunner().invoke(main, ["status", "rain"]).output
    assert "render[intro]" in status
    assert "render[end]" not in status
    adapter.tamper = None
    result = tick()
    assert result.exit_code == 0, result.output
    assert (pack / "render-log").read_text().splitlines() == ["intro", "end", "intro"]
    assert clip.read_text() == "intro"


def block_end(video, run):
    if run.get("item", {}).get("id") == "end":
        (run["work"] / "BLOCKED.md").write_text("No source for the ending.\n")


def test_a_blocked_agent_item_fails_alone_and_resumes_on_the_next_tick(agent_scenes):
    _, video, adapter = agent_scenes
    adapter.tamper = block_end
    result = tick()
    assert result.exit_code == 1, result.output
    assert "draft[end]: failed (1/" in result.output
    assert "No source for the ending." in result.output
    assert (video / "artifacts/draft/items/intro/draft.md").read_text() == "draft intro\n"
    assert not (video / "artifacts/draft/items/end").exists()
    assert not (video / "artifacts/assemble").exists()
    status = CliRunner().invoke(main, ["status", "rain"]).output
    assert "draft: failed — 1/2 complete. draft[end]: failed (Agent reported a blocker" in status

    adapter.tamper = None
    assert tick().exit_code == 0
    # Only the blocked item and the consumer run again.
    assert [run.get("item", {}).get("id", run["model"]) for run in adapter.runs] == [
        "intro",
        "end",
        "end",
        "assemble",
    ]
    assert (video / "artifacts/assemble/final.md").read_text() == "draft intro | draft end\n"


def previous_output(run):
    if "Previous output paths (JSON):\n" not in run["prompt"]:
        return None
    paths = run["prompt"].split("Previous output paths (JSON):\n", 1)[1].split("\nOwner's", 1)[0]
    return Path(json.loads(paths)["draft"]).read_text()


def test_rejected_agent_items_revise_their_own_previous_output(channel, tmp_path, monkeypatch):
    _, video, adapter = start_scenes(
        channel, tmp_path, monkeypatch, [WRITE, {**DRAFT, "gate": "drafts"}, ASSEMBLE]
    )
    seen = []
    adapter.tamper = lambda video, run: seen.append(previous_output(run))
    runner = CliRunner()
    assert "Waiting for gate 'drafts'" in tick().output
    shown = runner.invoke(main, ["gate", "show", "rain", "drafts"]).output
    revision = shown.split("Revision: ", 1)[1].splitlines()[0]
    rejected = runner.invoke(main, ["reject", "rain", "drafts", revision, "--note", "Shorter."])
    assert rejected.exit_code == 0, rejected.output

    assert "Waiting for gate 'drafts'" in tick().output
    first, second = adapter.runs[2:]
    # ADR-0013 per item: each rerun reads its own rejected output and the note.
    assert seen == [None, None, "draft intro\n", "draft end\n"]
    for run in (first, second):
        assert "Owner's rejection note:\nShorter." in run["prompt"]
    assert not (video / "artifacts/assemble").exists()
