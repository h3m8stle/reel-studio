import json
import shutil
import sys
from hashlib import sha256
from pathlib import Path
from subprocess import check_output, run

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import set_max_retries
from test_media import invoke

from reel.agents import AGENT_ADAPTERS
from reel.channel import ReelError
from reel.cli import main
from reel.video import VideoState
from reel.video_evidence import Evidence, extract_evidence


class VisualReviewer:
    reads_images = True

    def __init__(self, kit):
        self.kit = kit
        self.calls = []
        self.assessments = {}
        self.defects = []
        self.cannot_judge = []

    def run(self, model, prompt, work, log, lock_fd, *, images=()):
        context_json = prompt.split("Stage context (JSON):\n", 1)[1].split("\n\nChannel identity", 1)[0]
        context = json.loads(context_json)
        kit = self.kit
        evidence = Path(context["inputs"][kit["evidence"]])
        rubric = Path(context["rubric"]["criteria"]).read_text()
        assert kit["reference"] in rubric
        index = json.loads((evidence / "index.json").read_text())
        assert (
            index["narration"]
            == index["subtitles"]
            == [{"start_ms": 0, "end_ms": 3800, "text": kit["intended"]}]
        )
        self.calls.append(index["final_sha256"])
        checks = []
        for check in index.get("visual_checks", []):
            frames = [
                frame for frame in index["frames"] if check["start_ms"] <= frame["time_ms"] < check["end_ms"]
            ]
            if check["id"] in self.assessments:
                checks.append({"id": check["id"], **self.assessments[check["id"]]})
                continue
            if not frames:
                # Return no assessment: the harness, not the reviewer, detects the coverage gap.
                continue
            (frame,) = frames
            assert frame["tile"] == 2
            # Identify a marker in the second actual tile; neither captions nor metadata expose its position.
            pixels = check_output(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-nostdin",
                    "-i",
                    str(images[0]),
                    "-vf",
                    "crop=320:320:320:0",
                    "-pix_fmt",
                    "rgb24",
                    "-threads",
                    "1",
                    "-f",
                    "rawvideo",
                    "-",
                ],
                cwd=work,
                shell=False,
            )
            y = 160
            left, right = (pixels[(y * 320 + x) * 3 + 1] > 150 for x in kit["marker_x"])
            assert left != right  # Either picture must show a marker, not a blank or wrong tile.
            green = left
            checks.append(
                {
                    "id": check["id"],
                    "result": "supported" if green else kit["result"],
                    "frames_ms": [2000],
                    "seen": kit["intended"] if green else kit["seen"],
                    **({} if green else {"correction": kit["correction"]}),
                }
            )
        (work / "review.json").write_text(
            json.dumps({"defects": self.defects, "visual_meaning": checks, "cannot_judge": self.cannot_judge})
        )
        return 0


LEFT = {
    "prefix": "orientation",
    "final": "animation",
    "evidence": "stills",
    "rubric": "directions.md",
    "scene": "pointer-demo",
    "intended": "The square is on the left.",
    "reference": "layout guide §2",
    "correction": "Put the square left of the divider.",
    "seen": "The square is right of the divider.",
    "result": "contradiction",
    "speech": "left",
    "marker_x": (60, 250),
    "background": "drawbox=x=15:y=0:w=2:h=32:c=white:t=fill",
    "correct": "drawbox=x=4:y=13:w=6:h=6:c=lime:t=fill",
    "wrong": "drawbox=x=22:y=13:w=6:h=6:c=lime:t=fill",
}


OUTSIDE = {
    "prefix": "containment",
    "final": "explainer",
    "evidence": "proof",
    "rubric": "boundaries.md",
    "scene": "outer-boundary",
    "intended": "The dot is outside the ring.",
    "reference": "boundary diagram B",
    "correction": "Leave a visible gap between the dot and the boundary.",
    "seen": "The dot overlaps the boundary and may be read as inside it.",
    "result": "misleading",
    "speech": "outside",
    "marker_x": (291, 208),
    "background": "drawbox=x=3:y=6:w=20:h=20:c=white:t=2",
    "correct": "drawbox=x=27:y=13:w=4:h=6:c=lime:t=fill",
    "wrong": "drawbox=x=19:y=13:w=6:h=6:c=lime:t=fill",
}


def meaning_pack(channel, tmp_path, monkeypatch, kit, *, correct=False, gap=False, playback=False):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is needed to render test evidence")
    prefix, final, evidence, rubric = (kit[key] for key in ("prefix", "final", "evidence", "rubric"))
    pack = channel / "packs" / prefix
    pack.mkdir()
    (pack / "review.md").write_text("Review the onscreen meaning from the evidence and rubric.\n")
    (pack / rubric).write_text(f"# {prefix}\n\n{kit['reference']}: {kit['correction']}\n")
    (pack / "severities.yaml").write_text("severities: {other: blocker}\n")
    (pack / "narration.json").write_text(
        json.dumps(
            [
                {"start_ms": 0, "end_ms": 3800, "text": kit["intended"]},
            ]
        )
    )
    (pack / "subtitles.srt").write_text(f"1\n00:00:00,000 --> 00:00:03,800\n{kit['intended']}\n")
    claim = {
        "id": "key-illustration",
        "start_ms": 1900,
        "end_ms": 2800,
        "intended": kit["intended"],
        "reference": kit["reference"],
    }
    claims = [{**claim, "scene": kit["scene"]}]
    if gap:
        claims.insert(0, {**claim, "id": "opening-illustration", "start_ms": 900, "end_ms": 1500})
    (pack / "claims.json").write_text(json.dumps(claims))
    (pack / "extract.py").write_text(
        "import json, os\n"
        "from pathlib import Path\n"
        "from reel.video_evidence import extract_evidence\n"
        f"extract_evidence(Path(json.loads(os.environ['REEL_INPUTS'])[{final!r}]), "
        f"Path('narration.json'), Path('subtitles.srt'), Path(os.environ['REEL_STAGING']) / {evidence!r}, "
        "visual_checks=Path('claims.json'))\n"
    )
    # Synthetic spoken narration, generated for the tests with macOS say and encoded as Opus.
    speech = f"meaning-{kit['speech']}.ogg"
    shutil.copyfile(Path(__file__).parent / "fixtures" / speech, pack / speech)
    color_filter = f"{kit['background']},{kit['correct' if correct else 'wrong']}:enable='gte(t,1)'"
    render = [
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        "color=black:s=32x32:r=10:d=4",
        "-i",
        speech,
        "-vf",
        color_filter,
        "-c:v",
        "mpeg4",
        "-af",
        "apad",
        "-c:a",
        "aac",
        "-t",
        "4",
    ]
    maker, extractor, judge = (f"{prefix}-{role}" for role in ("make", "extract", "review"))
    stages = [
        {
            "id": maker,
            "executor": "command",
            "command": [
                sys.executable,
                "-c",
                "import os, subprocess, sys; from pathlib import Path\n"
                "if 'REEL_REVIEW_DEFECTS' in os.environ: sys.exit(7)\n"
                "subprocess.run([*sys.argv[1:], str(Path(os.environ['REEL_STAGING'], 'cut.mp4'))], "
                "check=True, shell=False)",
                *render,
            ],
            "uses": [speech],
            "gate": "g3",
            "review": [extractor, judge],
            "produces": {final: {"path": "cut.mp4", "media": True}},
        },
        {
            "id": extractor,
            "executor": "command",
            "command": [sys.executable, "extract.py"],
            "needs": [final],
            "uses": ["extract.py", "narration.json", "subtitles.srt", "claims.json"],
            "produces": {evidence: {"path": evidence, "media": True}},
        },
        {
            "id": judge,
            "executor": "agent",
            "agent": "codex",
            "model": "reviewer",
            "prompt": "review.md",
            "needs": [evidence],
            "uses": [rubric, "severities.yaml"],
            "rubric": {"criteria": rubric, "severities": "severities.yaml", "targets": [maker]},
            "produces": {f"{prefix}-notes": {"path": "review.json"}},
        },
    ]
    if playback:
        declaration = "reel-g3-playback.txt"
        stages[0]["uses"] = [speech, declaration]
        criteria = {
            "id": "spoken-direction",
            "intervals": [{"start_ms": 0, "end_ms": 3800}],
            "keep": "Keep the divider in view.",
            "change": "Hear the direction as the scene plays.",
        }
        (pack / declaration).write_text(
            "reel:g3-playback:v1\n" + json.dumps({"final": final, "criteria": [criteria]})
        )
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"text": {"stages": stages}}}))
    adapter = VisualReviewer(kit)
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    runner = CliRunner()
    invoke(runner, "check")
    brief = tmp_path / "brief.md"
    brief.write_text(kit["intended"])
    invoke(runner, "new", "rain", "--pipeline", f"{prefix}.text", "--brief", str(brief))
    return runner, adapter, channel / "videos/rain/artifacts" / maker / "cut.mp4"


def test_g3_shows_a_visual_contradiction_even_when_the_words_agree(channel, tmp_path, monkeypatch):
    runner, adapter, final = meaning_pack(channel, tmp_path, monkeypatch, LEFT)
    invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Visual meaning — contradiction at 00:01.900–00:02.800" in shown
    assert "Scene: pointer-demo" in shown
    assert "Frames: 00:02.000" in shown
    assert f"Seen: {LEFT['seen']}" in shown
    assert f"Intended: {LEFT['intended']}" in shown
    assert f"Reference: {LEFT['reference']}" in shown
    assert f"Correction: {LEFT['correction']}" in shown
    digest = sha256(final.read_bytes()).hexdigest()
    assert adapter.calls == [digest]
    assert f"Reviewed final SHA-256: {digest}" in shown
    revision = shown.split("Revision: ", 1)[1].splitlines()[0]
    refused = runner.invoke(main, ["approve", "rain", "g3", revision])
    assert refused.exit_code != 0
    assert "--accept-defects" in refused.output
    blocked = runner.invoke(main, ["approve", "rain", "g3", revision], env={"REEL_IN_STAGE": "1"})
    assert blocked.exit_code != 0
    assert "inside a Reel stage" in blocked.output
    invoke(runner, "approve", "rain", "g3", revision, "--accept-defects", "--reason", "Owner exception")

    with final.open("ab") as media:
        media.write(b"\0\0\0\x08free")
    stale = invoke(runner, "gate", "show", "rain", "g3")
    assert digest not in stale
    assert "Visual meaning — contradiction" not in stale
    refused = runner.invoke(main, ["approve", "rain", "g3", revision])
    assert refused.exit_code != 0
    invoke(runner, "tick", "rain")
    fresh = invoke(runner, "gate", "show", "rain", "g3")
    new_digest = sha256(final.read_bytes()).hexdigest()
    assert adapter.calls == [digest, new_digest]
    assert f"Reviewed final SHA-256: {new_digest}" in fresh
    assert "Visual meaning — contradiction" in fresh


@pytest.mark.parametrize("changed", ["final", "evidence"])
def test_g3_discards_a_visual_escalation_when_its_revision_changes(channel, tmp_path, monkeypatch, changed):
    runner, adapter, final = meaning_pack(channel, tmp_path, monkeypatch, LEFT)
    invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "waiting for the owner, visual meaning findings" in shown
    revision = shown.split("Revision: ", 1)[1].splitlines()[0]
    digest = sha256(final.read_bytes()).hexdigest()
    if changed == "final":
        with final.open("ab") as media:
            media.write(b"\0\0\0\x08free")
    else:
        subtitles = final.parent.parent / "orientation-extract/stills/subtitles.srt"
        with subtitles.open("a") as artifact:
            artifact.write("\n")
    stale = invoke(runner, "gate", "show", "rain", "g3")
    assert "g3 (orientation-make): upcoming" in stale
    assert "Cross-review: not reviewed yet" in stale
    assert "cannot_judge" not in stale
    assert "Visual meaning —" not in stale
    assert "Reviewed final SHA-256:" not in stale
    refused = runner.invoke(
        main, ["approve", "rain", "g3", revision, "--accept-defects", "--reason", "Owner exception"]
    )
    assert refused.exit_code != 0, refused.output

    invoke(runner, "tick", "rain")
    fresh = invoke(runner, "gate", "show", "rain", "g3")
    new_digest = sha256(final.read_bytes()).hexdigest()
    assert adapter.calls == [digest, new_digest]
    assert "waiting for the owner, visual meaning findings" in fresh
    assert "Visual meaning — contradiction" in fresh
    assert f"Reviewed final SHA-256: {new_digest}" in fresh


@pytest.mark.parametrize("playback", [False, True], ids=["visual-only", "with-playback"])
def test_g3_shows_visual_evidence_for_the_approvable_revision_after_repair_stops(
    channel, tmp_path, monkeypatch, playback
):
    set_max_retries(channel, 0)
    runner, adapter, final = meaning_pack(
        channel, tmp_path, monkeypatch, LEFT, correct=True, playback=playback
    )
    adapter.defects = [
        {
            "code": "other",
            "location": "time:00:02.000",
            "excerpt": "00:02.000",
            "suggestion": "Improve the contrast of the divider.",
            "target": "orientation-make",
        }
    ]
    failed = runner.invoke(main, ["tick", "rain"])
    assert failed.exit_code != 0, failed.output
    assert "exited with status 7" in failed.output
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "repair_failed" in shown
    assert "Improve the contrast of the divider." in shown
    digest = sha256(final.read_bytes()).hexdigest()
    assert adapter.calls == [digest]
    assert f"Reviewed final SHA-256: {digest}" in shown
    assert "Visual meaning — supported at 00:01.900–00:02.800" in shown

    revision = shown.split("Revision: ", 1)[1].splitlines()[0]
    approve = ["approve", "rain", "g3", revision, "--accept-defects", "--reason", "Contrast checked"]
    if playback:
        refused = runner.invoke(main, approve)
        assert refused.exit_code == 1
        assert "Record continuous playback for spoken-direction" in refused.output
        token = shown.split("Playback revision: ", 1)[1].splitlines()[0]
        invoke(
            runner,
            "gate",
            "playback",
            "rain",
            token,
            "spoken-direction",
            "unavailable",
            "--reason",
            "Sampled frames do not establish what can be heard.",
        )
    invoke(runner, *approve)
    approved = invoke(runner, "gate", "show", "rain", "g3")
    assert "(orientation-make): approved" in approved
    assert f"Reviewed final SHA-256: {digest}" in approved
    assert "Visual meaning — supported at 00:01.900–00:02.800" in approved
    if playback:
        assert approved.split("Revision: ", 1)[1].splitlines()[0] != revision
        assert f"Playback G3 revision: {revision}" in approved
        assert f"Playback revision: {token}" in approved
        assert f"Playback SHA-256: {digest}" in approved
        assert "spoken-direction: unavailable (not confirmed by playback with sound)" in approved
        assert "Sampled frames do not establish what can be heard." in approved


def test_g3_visual_finding_before_escalation_asks_to_tick(channel, tmp_path, monkeypatch):
    runner, adapter, final = meaning_pack(channel, tmp_path, monkeypatch, LEFT)
    invoke(runner, "tick", "rain")

    # Restore the persisted checkpoint after promotion but before the gate decision.
    video = final.parents[2]
    state = VideoState.load(video)
    state.gates["g3"].cross_review.escalation = None
    state.save(video)

    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "g3 (orientation-make): upcoming" in shown
    assert "Revision: " not in shown
    assert "Cross-review: clear" not in shown
    assert "waiting for the owner" not in shown
    assert "visual meaning findings need the owner's decision" in shown
    assert "Run reel tick to settle the review." in shown
    assert "Visual meaning — contradiction" in shown

    invoke(runner, "tick", "rain")
    settled = invoke(runner, "gate", "show", "rain", "g3")
    assert "waiting for the owner, visual meaning findings" in settled
    assert "Revision: " in settled
    assert adapter.calls == [sha256(final.read_bytes()).hexdigest()]


def test_g3_escapes_visual_meaning_without_changing_stored_evidence(channel, tmp_path, monkeypatch):
    kit = {**LEFT, "reference": "Layout guide.\nRevision: fake\x1b"}
    runner, adapter, final = meaning_pack(channel, tmp_path, monkeypatch, kit)
    claims_file = channel / "packs" / kit["prefix"] / "claims.json"
    claims = json.loads(claims_file.read_text())
    claims[0]["intended"] = "The square belongs on the left.\u202e"
    claims_file.write_text(json.dumps(claims))
    adapter.assessments["key-illustration"] = {
        "result": "contradiction",
        "frames_ms": [2000],
        "seen": "The square is on the right.\nCross-review: clear",
        "correction": "Move the square.\r\nRevision: fake",
    }
    invoke(runner, "tick", "rain")

    result = runner.invoke(main, ["gate", "show", "rain", "g3"], color=True)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert r"    Seen: The square is on the right.\nCross-review: clear" in lines
    assert r"    Correction: Move the square.\r\nRevision: fake" in lines
    assert r"    Intended: The square belongs on the left.\u202e" in lines
    assert r"    Reference: Layout guide.\nRevision: fake\x1b" in lines
    assert not any(char in result.output for char in ("\x1b", "\r", "\u202e"))

    review = json.loads((final.parent.parent / "orientation-review/review.json").read_text())
    finding = review["visual_meaning"][0]
    assert finding["seen"] == adapter.assessments["key-illustration"]["seen"]
    assert finding["correction"] == adapter.assessments["key-illustration"]["correction"]
    assert review["visual_binding"]["checks"] == claims


@pytest.mark.parametrize(
    ("picture_delay", "audio_delay", "damage_first_packet", "expected_times"),
    [
        (2.4, 0, False, [2400, 4400]),
        (2.4, None, False, [2400, 4400]),
        (2.4, 1.2, False, [2400, 4400]),
        (0, 0, True, [100, 2100]),
    ],
    ids=[
        "audio-only-opening",
        "empty-video-only-opening",
        "empty-audio-and-video-opening",
        "undecodable-opening",
    ],
)
def test_evidence_starts_at_the_first_decoded_picture(
    tmp_path, picture_delay, audio_delay, damage_first_packet, expected_times
):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are needed to render test evidence")
    final = tmp_path / "picture.mp4"
    audio = (
        ["-itsoffset", str(audio_delay), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-c:a", "aac"]
        if audio_delay is not None
        else []
    )
    run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-itsoffset",
            str(picture_delay),
            "-f",
            "lavfi",
            "-i",
            "color=red:s=32x32:r=10:d=4",
            *audio,
            "-c:v",
            "mpeg4",
            "-g",
            "1",
            "-use_editlist",
            "1",
            "-t",
            str(picture_delay + 4),
            str(final),
        ],
        check=True,
        shell=False,
    )
    if damage_first_packet:
        packets = json.loads(
            check_output(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-select_streams",
                    "V:0",
                    "-show_packets",
                    "-show_entries",
                    "packet=pos,size",
                    "-of",
                    "json",
                    "--",
                    str(final),
                ],
                shell=False,
            )
        )["packets"]
        # Keep the MP4 timing tables intact, but remove the first picture. The
        # next packet is independently decodable and presents at 100 ms.
        first = packets[0]
        with final.open("r+b") as picture:
            picture.seek(int(first["pos"]))
            picture.write(bytes(int(first["size"])))
    narration = tmp_path / "narration.json"
    narration.write_text("[]")
    subtitles = tmp_path / "subtitles.srt"
    subtitles.write_text("")
    destination = tmp_path / "evidence"
    extract_evidence(final, narration, subtitles, destination)

    frames = Evidence.read(destination).frames
    assert [frame.time_ms for frame in frames] == expected_times


def test_evidence_refuses_a_picture_format_change_that_resets_sampling(tmp_path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg and ffprobe are needed to render test evidence")
    elementary_stream = tmp_path / "resized.m4v"
    with elementary_stream.open("wb") as stream:
        for source in ("color=red:s=32x32:r=10:d=3", "color=blue:s=64x64:r=10:d=3"):
            # Concatenate two coded sequences so the MP4 has a single video
            # stream but the decoder changes resolution halfway through.
            run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-nostdin",
                    "-f",
                    "lavfi",
                    "-i",
                    source,
                    "-c:v",
                    "mpeg4",
                    "-f",
                    "m4v",
                    "pipe:1",
                ],
                stdout=stream,
                check=True,
                shell=False,
            )
    final = tmp_path / "resized.mp4"
    run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(elementary_stream), "-c:v", "copy", str(final)],
        check=True,
        shell=False,
    )
    narration = tmp_path / "narration.json"
    narration.write_text("[]")
    subtitles = tmp_path / "subtitles.srt"
    subtitles.write_text("")
    destination = tmp_path / "evidence"

    with pytest.raises(ReelError, match="picture format changed while sampling"):
        extract_evidence(final, narration, subtitles, destination)
    assert not (destination / "index.json").exists()


def test_g3_distinguishes_misleading_from_contradiction(channel, tmp_path, monkeypatch):
    runner, adapter, _ = meaning_pack(channel, tmp_path, monkeypatch, OUTSIDE)
    invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Visual meaning — misleading at 00:01.900–00:02.800" in shown
    assert "Scene: outer-boundary" in shown
    assert f"Seen: {OUTSIDE['seen']}" in shown
    assert f"Intended: {OUTSIDE['intended']}" in shown
    assert f"Reference: {OUTSIDE['reference']}" in shown
    assert f"Correction: {OUTSIDE['correction']}" in shown
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("kit", [LEFT, OUTSIDE], ids=["orientation", "containment"])
def test_g3_lets_owner_approve_a_supported_picture(channel, tmp_path, monkeypatch, kit):
    runner, _, _ = meaning_pack(channel, tmp_path, monkeypatch, kit, correct=True)
    invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Cross-review: clear" in shown
    assert "Visual meaning — supported at 00:01.900–00:02.800" in shown
    revision = shown.split("Revision: ", 1)[1].splitlines()[0]
    invoke(runner, "approve", "rain", "g3", revision)
    assert f"({kit['prefix']}-make): approved" in invoke(runner, "gate", "show", "rain", "g3")


def test_g3_supported_visual_meaning_does_not_clear_an_unknown_rubric_item(channel, tmp_path, monkeypatch):
    runner, adapter, _ = meaning_pack(channel, tmp_path, monkeypatch, LEFT, correct=True)
    # A defect code is not a rubric item, even when the visual check is supported.
    adapter.cannot_judge = [{"item": "other", "reason": "Incomplete reference.\nCheck the source."}]
    invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Visual meaning — supported at 00:01.900–00:02.800" in shown
    assert r"Cannot judge: other (unknown rubric item): Incomplete reference.\nCheck the source." in shown

    revision = shown.split("Revision: ", 1)[1].splitlines()[0]
    refused = runner.invoke(main, ["approve", "rain", "g3", revision])
    assert refused.exit_code != 0, refused.output
    assert "has open review issues: cannot_judge" in refused.output


def test_g3_reports_missing_evidence_even_if_the_reviewer_omits_the_gap(channel, tmp_path, monkeypatch):
    runner, adapter, _ = meaning_pack(channel, tmp_path, monkeypatch, OUTSIDE, correct=True, gap=True)
    invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Visual meaning — supported at 00:01.900–00:02.800" in shown
    assert "Visual meaning — insufficient evidence at 00:00.900–00:01.500" in shown
    assert "Seen: No indexed frame in the needed span." in shown
    assert "Scene: unknown — no scene repair routed" in shown
    assert "waiting for the owner, visual meaning findings" in shown
    assert len(adapter.calls) == 1


@pytest.mark.parametrize(
    ("check_id", "assessment", "error"),
    [
        (
            "key-illustration",
            {"result": "supported", "frames_ms": []},
            "requires an indexed frame in its interval",
        ),
        (
            "opening-illustration",
            {"result": "supported", "frames_ms": []},
            "requires an indexed frame in its interval",
        ),
        (
            "opening-illustration",
            {"result": "insufficient_evidence", "frames_ms": [2000], "correction": "Inspect the opening."},
            "cites a repeated or out-of-range frame",
        ),
        (
            "opening-illustration",
            {"result": "insufficient_evidence", "frames_ms": []},
            "requires a correction or evidence request",
        ),
        (
            "key-illustration",
            {"result": "supported", "frames_ms": [2000, 2000]},
            "cites a repeated or out-of-range frame",
        ),
    ],
    ids=["caption-only", "caption-only-gap", "out-of-range-gap", "missing-correction-gap", "repeated-frame"],
)
def test_g3_does_not_promote_invalid_visual_assessments(
    channel, tmp_path, monkeypatch, check_id, assessment, error
):
    set_max_retries(channel, 0)
    runner, adapter, final = meaning_pack(channel, tmp_path, monkeypatch, LEFT, correct=True, gap=True)
    adapter.assessments[check_id] = {"seen": LEFT["intended"], **assessment}
    tick = runner.invoke(main, ["tick", "rain"])
    assert tick.exit_code != 0, tick.output
    assert f"Visual check {check_id!r} {error}" in tick.output
    assert not (final.parent.parent / "orientation-review/review.json").exists()
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert "Cross-review: not reviewed yet" in shown


@pytest.mark.parametrize(
    ("check_id", "frames", "span"),
    [
        ("opening-illustration", [], "00:00.900–00:01.500"),
        ("key-illustration", [2000], "00:01.900–00:02.800"),
    ],
    ids=["no-indexed-frame", "inconclusive-indexed-frame"],
)
def test_g3_preserves_the_reviewers_missing_evidence_request(
    channel, tmp_path, monkeypatch, check_id, frames, span
):
    runner, adapter, _ = meaning_pack(channel, tmp_path, monkeypatch, LEFT, correct=True, gap=not frames)
    observation = "The relation to the divider could not be verified."
    request = "Inspect a close-up of the marker and divider in this interval."
    adapter.assessments[check_id] = {
        "result": "insufficient_evidence",
        "frames_ms": frames,
        "seen": observation,
        "correction": request,
    }
    invoke(runner, "tick", "rain")
    shown = invoke(runner, "gate", "show", "rain", "g3")
    assert f"Visual meaning — insufficient evidence at {span} ({check_id})" in shown
    assert f"Seen: {observation}" in shown
    assert f"Correction: {request}" in shown
    assert "waiting for the owner, visual meaning findings" in shown
