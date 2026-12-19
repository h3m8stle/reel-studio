import json
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from pipeline_helpers import declare_check
from test_cross_review import reviewer_stage
from test_media import git, invoke
from test_video_review import defect
from test_video_review import video_review as video_review

from reel.agents import AGENT_ADAPTERS
from reel.cli import main


def make_video(
    channel, tmp_path, kit, criteria, video_filter, *, review=None, audio="anullsrc", eol="\n", before=()
):
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg is needed to generate the playback fixture")
    pack = channel / "packs" / kit
    pack.mkdir(exist_ok=True)
    final = pack / f"{kit}.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=black:s=32x32:r=10:d=2",
            "-f",
            "lavfi",
            "-i",
            audio,
            "-vf",
            video_filter,
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            "-t",
            "2",
            str(final),
        ],
        check=True,
        shell=False,
        cwd=pack,
    )
    uses = [final.name]
    declaration = pack / "reel-g3-playback.txt"
    if criteria is not None:
        declaration.write_text(
            "reel:g3-playback:v1\n" + json.dumps({"final": kit, "criteria": criteria}), newline=eol
        )
    if declaration.exists():
        uses.append(declaration.name)
    maker = {
        "id": f"render-{kit}",
        "executor": "command",
        "command": [
            sys.executable,
            "-c",
            "import os, shutil, sys; from pathlib import Path; "
            "shutil.copyfile(sys.argv[1], Path(os.environ['REEL_STAGING'], sys.argv[1]))",
            final.name,
        ],
        "uses": uses,
        "gate": "g3",
        "produces": {kit: {"path": final.name, "media": True}},
    }
    stages = [*before, maker]
    if review:
        maker["review"] = [stage["id"] for stage in review]
        stages.extend(review)
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"main": {"stages": stages}}}))
    runner = CliRunner()
    brief = tmp_path / "brief.md"
    brief.write_text("Show the worked example.")
    invoke(runner, "check")
    invoke(runner, "new", kit, "--pipeline", f"{kit}.main", "--brief", str(brief))
    return runner, channel / "videos" / kit / "artifacts" / maker["id"] / final.name


def revision(shown, label="Revision"):
    prefix = f"{label}: "
    return next(line.removeprefix(prefix) for line in shown.splitlines() if line.startswith(prefix))


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_comparison_needs_owner_playback_and_keeps_a_finding(channel, tmp_path, newline):
    runner, final = make_video(
        channel,
        tmp_path,
        "layout",
        [
            {
                "id": "same-camera",
                "intervals": [{"start_ms": 100, "end_ms": 700}, {"start_ms": 1100, "end_ms": 1700}],
                "keep": "Keep the camera and room layout fixed.",
                "change": "Add only the rug.",
            },
            {
                "id": "explanation",
                "intervals": [{"start_ms": 0, "end_ms": 1800}],
                "keep": "Use the same labels throughout.",
                "change": "Introduce the result after the setup.",
            },
        ],
        "drawbox=x=2:y=4:w=4:h=4:c=white:t=fill:enable='lt(t,1)',"
        "drawbox=x=20:y=4:w=4:h=4:c=white:t=fill:enable='gte(t,1)'",
        eol=newline,
    )
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "layout")
    shown = invoke(runner, "gate", "show", "layout", "g3")
    rev = revision(shown)
    assert f"Playback MP4: {final}" in shown
    assert f"Playback SHA-256: {sha256(final.read_bytes()).hexdigest()}" in shown
    assert "same-camera: not recorded" in shown
    assert "00:00.100–00:00.700 ↔ 00:01.100–00:01.700" in shown
    assert "Keep the camera and room layout fixed." in shown
    assert "Add only the rug." in shown
    refused = runner.invoke(main, ["approve", "layout", "g3", rev])
    assert refused.exit_code != 0
    assert "Record continuous playback" in refused.output

    invoke(
        runner,
        "gate",
        "playback",
        "layout",
        revision(shown, "Playback revision"),
        "same-camera",
        "finding",
        "--reason",
        "The camera moved right between the two spans.",
    )
    shown = invoke(runner, "gate", "show", "layout", "g3")
    assert revision(shown) == rev
    assert "same-camera: finding (played with sound)" in shown
    assert "The camera moved right between the two spans." in shown
    assert "(render-layout): waiting" in shown
    pending = runner.invoke(main, ["approve", "layout", "g3", rev])
    assert pending.exit_code != 0
    assert "Record continuous playback for explanation" in pending.output
    invoke(runner, "reject", "layout", "g3", rev, "--note", "Lock the camera for both shots.")
    assert "Waiting for gate 'g3'" in invoke(runner, "tick", "layout")
    rerun = invoke(runner, "gate", "show", "layout", "g3")
    assert "same-camera: not recorded" in rerun


class TranscriptReviewer:
    reads_images = True

    def run(self, model, prompt, work, log, lock_fd, *, images=()):
        context = json.loads(
            prompt.split("Stage context (JSON):\n", 1)[1].split("\n\nChannel identity", 1)[0]
        )
        evidence = Path(context["inputs"]["evidence"])
        index = json.loads((evidence / "index.json").read_bytes())
        assert index["narration"] == [{"start_ms": 0, "end_ms": 500, "text": "A second beep follows."}]
        assert not list(evidence.glob("*.mp4"))
        review = {
            "defects": [],
            "cannot_judge": [{"item": "Audible second beep", "reason": "Only the transcript was reviewed."}],
        }
        (work / "review.json").write_text(json.dumps(review))
        return 0


def test_asr_does_not_listen_and_changed_final_needs_a_new_receipt(channel, tmp_path, monkeypatch):
    kit = "beeps"
    pack = channel / "packs" / kit
    pack.mkdir()
    (pack / "review.md").write_text("Verify the supplied transcript.")
    (pack / "rubric.md").write_text("Check that the transcript names the sounds.")
    (pack / "severities.yaml").write_text("severities: {other: blocker}\n")
    # ASR fixture correctly names the intended sound. The rendered audio has only
    # one beep, ending long before the single interval where another should occur.
    (pack / "asr.json").write_text('[{"start_ms":0,"end_ms":500,"text":"A second beep follows."}]')
    (pack / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:00,500\nA second beep follows.\n")
    (pack / "extract.py").write_text(
        "from json import loads\n"
        "from os import environ\n"
        "from pathlib import Path\n"
        "from reel.video_evidence import extract_evidence\n"
        "extract_evidence(Path(loads(environ['REEL_INPUTS'])['beeps']), Path('asr.json'), "
        "Path('captions.srt'), Path(environ['REEL_STAGING'], 'evidence'))\n"
    )
    extract = {
        "id": "extract",
        "executor": "command",
        "command": [sys.executable, "extract.py"],
        "needs": [kit],
        "uses": ["extract.py", "asr.json", "captions.srt"],
        "produces": {"evidence": {"path": "evidence", "media": True}},
    }
    judge = reviewer_stage()
    judge["needs"] = ["evidence"]
    judge["rubric"]["targets"] = [f"render-{kit}"]
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", TranscriptReviewer())
    runner, final = make_video(
        channel,
        tmp_path,
        kit,
        [
            {
                "id": "second-beep",
                "intervals": [{"start_ms": 800, "end_ms": 1700}],
                "keep": "Keep the pitch recognizable.",
                "change": "Hear a second beep separated by a pause.",
            }
        ],
        "null",
        review=[extract, judge],
        audio="aevalsrc=sin(2*PI*440*t)*lt(t\\,0.2)",
    )

    invoke(runner, "tick", kit)
    shown = invoke(runner, "gate", "show", kit, "g3")
    assert "Cross-review: waiting for the owner" in shown
    unjudged = "Cannot judge: Audible second beep (unknown rubric item): Only the transcript was reviewed."
    assert unjudged in shown
    assert "second-beep: not recorded — 00:00.800–00:01.700" in shown
    token = revision(shown, "Playback revision")

    def record_args(result, reason):
        return ["gate", "playback", kit, token, "second-beep", result, "--reason", reason]

    denied = runner.invoke(main, record_args("pass", "The text is correct."), env={"REEL_IN_STAGE": "1"})
    assert denied.exit_code != 0
    assert "inside a Reel stage" in denied.output
    blank = runner.invoke(main, record_args("pass", " "))
    assert blank.exit_code != 0
    assert "non-blank" in blank.output
    invoke(runner, *record_args("unavailable", "The speakers are disconnected."))
    shown = invoke(runner, "gate", "show", kit, "g3")
    assert "second-beep: unavailable (not confirmed by playback with sound)" in shown
    invoke(runner, *record_args("finding", "The second beep does not occur in the specified span."))
    shown = invoke(runner, "gate", "show", kit, "g3")
    assert "second-beep: finding (played with sound)" in shown
    assert "The second beep does not occur in the specified span." in shown
    unaccepted = runner.invoke(main, ["approve", kit, "g3", revision(shown)])
    assert unaccepted.exit_code == 1
    assert "has open review issues: cannot_judge" in unaccepted.output

    # Add a harmless trailing MP4 box to the pack source. The same maker and
    # extractor promote fresh artifacts, without any playback being inferred.
    with (pack / final.name).open("ab") as source:
        source.write(b"\0\0\0\x08free")
    invoke(runner, "tick", kit)
    shown = invoke(runner, "gate", "show", kit, "g3")
    assert "Previous playback receipt is stale" in shown
    assert "second-beep: not recorded" in shown
    assert "second beep does not occur" not in shown
    refused = runner.invoke(main, record_args("pass", "The updated version sounds correct."))
    assert refused.exit_code != 0
    assert "does not match the requested revision" in refused.output
    skipped_playback = runner.invoke(
        main, ["approve", kit, "g3", revision(shown), "--accept-defects", "--reason", "Accept review limits."]
    )
    assert skipped_playback.exit_code == 1
    assert "Record continuous playback" in skipped_playback.output


def playback_manifest(channel, declaration, *, foreach=False):
    pack = channel / "packs" / "demo"
    (pack / "reel-g3-playback.txt").write_text(declaration)
    maker = {
        "id": "render",
        "executor": "command",
        "command": [sys.executable, "-c", "raise SystemExit('must not render an invalid declaration')"],
        "uses": ["reel-g3-playback.txt"],
        "gate": "g3",
        "produces": {"final": {"path": "cut.mp4", "media": True}},
    }
    stages = [maker]
    if foreach:
        maker["foreach"] = {"artifact": "scenes", "format": "json"}
        stages.insert(
            0,
            {
                "id": "scenes",
                "executor": "command",
                "command": [sys.executable, "-c", "raise SystemExit('must not start an invalid pipeline')"],
                "produces": {"scenes": {"path": "scenes.json"}},
            },
        )
    (pack / "pack.yaml").write_text(yaml.safe_dump({"pipelines": {"text": {"stages": stages}}}))


def test_check_rejects_foreach_g3_with_explicit_playback_opt_in(channel, tmp_path):
    declaration = (
        'reel:g3-playback:v1\n{"final":"final","criteria":[{"id":"motion",'
        '"intervals":[{"start_ms":0,"end_ms":500}],"keep":"Fixed camera.","change":"A fade."}]}'
    )
    playback_manifest(channel, declaration, foreach=True)
    runner = CliRunner()
    brief = tmp_path / "brief.md"
    brief.write_text("A video with one final cut.")
    for args in (["check"], ["new", "motion", "--pipeline", "demo.text", "--brief", str(brief)]):
        denied = runner.invoke(main, args)
        assert denied.exit_code != 0
        assert "playback" in denied.output
        assert "foreach" in denied.output

    playback_manifest(channel, "Ordinary production notes, not a playback declaration.", foreach=True)
    invoke(runner, "check")


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ("{", "Invalid G3 playback declaration"),
        ('{"final":"missing","criteria":[ITEM]}', "must name an MP4 media artifact"),
        ('{"final":"final","criteria":[ITEM, ITEM]}', "Playback criterion IDs must be unique"),
        ('{"final":"final","criteria":[REVERSED]}', "must end after it starts"),
    ],
)
def test_check_rejects_invalid_playback_declarations_before_render(channel, tmp_path, contents, expected):
    item = (
        '{"id":"motion","intervals":[{"start_ms":0,"end_ms":500}],"keep":"Fixed camera.","change":"A fade."}'
    )
    reversed_span = item.replace('"start_ms":0', '"start_ms":600')
    contents = contents.replace("ITEM", item).replace("REVERSED", reversed_span)
    playback_manifest(channel, f"reel:g3-playback:v1\n{contents}")
    runner = CliRunner()
    brief = tmp_path / "brief.md"
    brief.write_text("An invalid pack must not be used.")
    for args in (["check"], ["new", "motion", "--pipeline", "demo.text", "--brief", str(brief)]):
        denied = runner.invoke(main, args)
        assert denied.exit_code != 0
        assert expected in denied.output


def test_interrupted_playback_update_preserves_receipt_without_leaving_untracked_files(channel, tmp_path):
    runner, _ = make_video(
        channel,
        tmp_path,
        "motion",
        [
            {
                "id": "opening",
                "intervals": [{"start_ms": 0, "end_ms": 400}],
                "keep": "Keep the camera fixed.",
                "change": "Fade in from black.",
            }
        ],
        "fade=in:st=0:d=0.4",
    )
    invoke(runner, "tick", "motion")
    token = revision(invoke(runner, "gate", "show", "motion", "g3"), "Playback revision")
    record = ["gate", "playback", "motion", token, "opening"]
    invoke(runner, *record, "unavailable", "--reason", "No player on this machine.")
    before = git(channel, "status", "--porcelain", "--untracked-files=all", "--", "videos/motion")

    # Interrupt the CLI at the filesystem boundary, before replacing the receipt.
    crash = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys\n"
            "from click.testing import CliRunner\n"
            "from reel.cli import main\n"
            "def crash(event, args):\n"
            "    if event == 'os.rename' and args[1].endswith('/g3-playback.json'):\n"
            "        os._exit(73)\n"
            "sys.addaudithook(crash)\n"
            "sys.exit(CliRunner().invoke(main, sys.argv[1:]).exit_code)\n",
            *record,
            "finding",
            "--reason",
            "There was no fade.",
        ],
        cwd=channel,
        check=False,
        shell=False,
    )
    assert crash.returncode == 73
    shown = invoke(runner, "gate", "show", "motion", "g3")
    assert "opening: unavailable (not confirmed by playback with sound)" in shown
    assert "No player on this machine." in shown
    assert git(channel, "status", "--porcelain", "--untracked-files=all", "--", "videos/motion") == before

    invoke(runner, *record, "finding", "--reason", "There was no fade.")
    assert "There was no fade." in invoke(runner, "gate", "show", "motion", "g3")


def test_legacy_media_uses_same_filename_without_opting_in(channel, tmp_path):
    pack = channel / "packs" / "legacy"
    pack.mkdir()
    (pack / "reel-g3-playback.txt").write_text("A legacy production note, not a playback declaration.")
    runner, _ = make_video(channel, tmp_path, "legacy", None, "null")

    invoke(runner, "tick", "legacy")
    shown = invoke(runner, "gate", "show", "legacy", "g3")
    assert "Playback MP4:" not in shown
    invoke(runner, "approve", "legacy", "g3", revision(shown))
    assert "(render-legacy): approved" in invoke(runner, "gate", "show", "legacy", "g3")


def test_text_only_g3_needs_no_playback_receipt(channel, tmp_path):
    manifest = channel / "packs/demo/pack.yaml"
    pack = yaml.safe_load(manifest.read_text())
    pack["pipelines"]["text"]["stages"][0]["gate"] = "g3"
    manifest.write_text(yaml.safe_dump(pack))
    runner = CliRunner()
    brief = tmp_path / "brief.md"
    brief.write_text("Review text only.")
    invoke(runner, "new", "text-only", "--pipeline", "demo.text", "--brief", str(brief))

    invoke(runner, "tick", "text-only")
    shown = invoke(runner, "gate", "show", "text-only", "g3")
    assert "Playback MP4:" not in shown
    invoke(runner, "approve", "text-only", "g3", revision(shown))
    assert "(write): approved" in invoke(runner, "gate", "show", "text-only", "g3")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("rm ../../videos/motion/g3-playback.json", "Record continuous playback"),
        (
            "sed 's/Fade in/Fade out/' reel-g3-playback.txt > changed && mv changed reel-g3-playback.txt",
            "The pipeline changed during approval checks",
        ),
    ],
)
def test_approval_rechecks_playback_after_blocking_checks(channel, tmp_path, change, message):
    runner, _ = make_video(
        channel,
        tmp_path,
        "motion",
        [
            {
                "id": "opening",
                "intervals": [{"start_ms": 0, "end_ms": 400}],
                "keep": "Keep the camera fixed.",
                "change": "Fade in from black.",
            }
        ],
        "fade=in:st=0:d=0.4",
    )
    pack = channel / "packs/motion"
    policy = pack / "policy.sh"
    policy.write_text("exit 0\n")
    declare_check(pack, "pack.yaml", "policy", "motion", ["sh", "policy.sh"], uses=["policy.sh"])
    invoke(runner, "tick", "motion")
    shown = invoke(runner, "gate", "show", "motion", "g3")
    token = revision(shown, "Playback revision")
    invoke(runner, "gate", "playback", "motion", token, "opening", "pass", "--reason", "Fade confirmed.")
    policy.write_text(change + "\n")
    refused = runner.invoke(main, ["approve", "motion", "g3", revision(shown)])
    assert refused.exit_code == 1, refused.output
    assert message in refused.output


def test_changed_criteria_invalidate_a_receipt_even_for_the_same_mp4(channel, tmp_path):
    runner, final = make_video(
        channel,
        tmp_path,
        "motion",
        [
            {
                "id": "opening",
                "intervals": [{"start_ms": 0, "end_ms": 400}],
                "keep": "Keep the marker centered.",
                "change": "Fade the marker in.",
            }
        ],
        "drawbox=x=12:y=12:w=8:h=8:c=white:t=fill,fade=in:st=0:d=0.4",
    )
    invoke(runner, "tick", "motion")
    shown = invoke(runner, "gate", "show", "motion", "g3")
    token = revision(shown, "Playback revision")
    invoke(
        runner,
        "gate",
        "playback",
        "motion",
        token,
        "opening",
        "pass",
        "--reason",
        "The centered marker fades in.",
    )
    assert "opening: pass (played with sound)" in invoke(runner, "gate", "show", "motion", "g3")
    digest = sha256(final.read_bytes()).hexdigest()

    declaration = channel / "packs/motion/reel-g3-playback.txt"
    declaration.write_text(declaration.read_text().replace("Fade the marker in.", "Fade the marker out."))
    invoke(runner, "tick", "motion")
    updated = invoke(runner, "gate", "show", "motion", "g3")
    assert revision(updated) == revision(shown)
    assert f"Playback SHA-256: {digest}" in updated
    assert "opening: not recorded" in updated
    assert "Fade the marker out." in updated
    refused = runner.invoke(
        main, ["gate", "playback", "motion", token, "opening", "pass", "--reason", "Saw the earlier check."]
    )
    assert refused.exit_code != 0
    assert "does not match the requested revision" in refused.output
    invoke(
        runner,
        "gate",
        "playback",
        "motion",
        revision(updated, "Playback revision"),
        "opening",
        "finding",
        "--reason",
        "The marker fades in, not out.",
    )
    invoke(runner, "approve", "motion", "g3", revision(updated))
    assert "opening: finding (played with sound)" in invoke(runner, "gate", "show", "motion", "g3")


def test_approved_g3_refreshes_stale_playback_without_rewriting_approval(channel, tmp_path):
    script = {
        "id": "script",
        "executor": "command",
        "command": ["sh", "-c", 'printf "Approved script\\n" > "$REEL_STAGING/script.md"'],
        "gate": "g2",
        "produces": {"script": {"path": "script.md"}},
    }
    runner, final = make_video(
        channel,
        tmp_path,
        "motion",
        [
            {
                "id": "opening",
                "intervals": [{"start_ms": 0, "end_ms": 400}],
                "keep": "Keep the marker centered.",
                "change": "Fade the marker in.",
            },
            {
                "id": "ending",
                "intervals": [{"start_ms": 1400, "end_ms": 1800}],
                "keep": "Keep the camera fixed.",
                "change": "Hold the last frame.",
            },
        ],
        "drawbox=x=12:y=12:w=8:h=8:c=white:t=fill,fade=in:st=0:d=0.4",
        before=[script],
    )
    invoke(runner, "tick", "motion")
    invoke(runner, "approve", "motion", "g2", revision(invoke(runner, "gate", "show", "motion", "g2")))
    invoke(runner, "tick", "motion")
    shown = invoke(runner, "gate", "show", "motion", "g3")
    approved = revision(shown)
    old_token = revision(shown, "Playback revision")

    def record(token, criterion, result, reason):
        return ["gate", "playback", "motion", token, criterion, result, "--reason", reason]

    invoke(runner, *record(old_token, "opening", "pass", "The centered marker fades in."))
    invoke(runner, *record(old_token, "ending", "pass", "The camera holds on the marker."))
    invoke(runner, "approve", "motion", "g3", approved)
    original_digest = sha256(final.read_bytes()).hexdigest()
    declaration = channel / "packs/motion/reel-g3-playback.txt"
    original = declaration.read_text()
    declaration.write_text(original.replace("Fade the marker in.", "Fade the marker out."))
    invoke(runner, "tick", "motion")
    updated = invoke(runner, "gate", "show", "motion", "g3")
    token = revision(updated, "Playback revision")
    assert "(render-motion): approved" in updated
    assert revision(updated) == approved
    assert f"Playback SHA-256: {original_digest}" in updated
    assert "Previous playback receipt is stale" in updated

    stale = runner.invoke(main, record(old_token, "opening", "pass", "Try an old token."))
    assert stale.exit_code != 0
    assert "does not match the requested revision" in stale.output
    blocked = runner.invoke(
        main, record(token, "opening", "pass", "Try inside a stage."), env={"REEL_IN_STAGE": "1"}
    )
    assert blocked.exit_code != 0
    assert "inside a Reel stage" in blocked.output

    upstream = channel / "videos/motion/artifacts/script/script.md"
    original_script = upstream.read_text()
    upstream.write_text("Edited after the script approval.\n")
    assert "(script): waiting" in invoke(runner, "gate", "show", "motion", "g2")
    assert "(render-motion): approved" in invoke(runner, "gate", "show", "motion", "g3")
    denied = runner.invoke(main, record(token, "opening", "pass", "Try while G2 is unresolved."))
    assert denied.exit_code != 0
    assert "g2" in denied.output
    upstream.write_text(original_script)

    invoke(runner, *record(token, "opening", "finding", "The marker fades in, not out."))
    partial = invoke(runner, "gate", "show", "motion", "g3")
    assert "opening: finding (played with sound)" in partial
    assert "ending: not recorded" in partial
    assert "record each result with reel gate playback" in partial
    invoke(runner, *record(token, "ending", "unavailable", "No sound is available for the ending."))
    refreshed = invoke(runner, "gate", "show", "motion", "g3")
    assert "opening: finding (played with sound)" in refreshed
    assert "ending: unavailable (not confirmed by playback with sound)" in refreshed
    assert "(render-motion): approved" in refreshed
    assert revision(refreshed) == approved
    denied = runner.invoke(main, record(token, "opening", "pass", "Try replacing completed evidence."))
    assert denied.exit_code != 0
    assert "already recorded" in denied.output
    assert "opening: finding (played with sound)" in invoke(runner, "gate", "show", "motion", "g3")

    declaration.write_text(original)
    invoke(runner, "tick", "motion")
    restored = invoke(runner, "gate", "show", "motion", "g3")
    assert revision(restored) == approved
    assert revision(restored, "Playback revision") == old_token
    assert "opening: pass (played with sound)" in restored
    assert "The centered marker fades in." in restored
    assert "ending: pass (played with sound)" in restored


@pytest.mark.parametrize("review_issue", ["defect", "cannot-judge", "mixed"])
def test_cross_review_acceptance_preserves_playback_for_the_same_mp4(
    channel, tmp_path, video_review, review_issue
):
    stages, adapter = video_review
    reviewer, maker, extractor = stages
    pack = channel / "packs" / "demo"
    manifest = pack / "pack.yaml"
    maker["uses"] = ["reel-g3-playback.txt"]
    (pack / "reel-g3-playback.txt").write_text(
        "reel:g3-playback:v1\n"
        '{"final":"final","criteria":[{"id":"opening","intervals":[{"start_ms":0,"end_ms":1000}],'
        '"keep":"Use the red background.","change":"Show a transition."}]}'
    )
    manifest.write_text(yaml.safe_dump({"pipelines": {"text": {"stages": [reviewer, maker, extractor]}}}))
    if review_issue != "cannot-judge":
        adapter.defects = lambda _: [defect()]
    if review_issue != "defect":
        adapter.cannot_judge = [{"item": "Opening audio", "reason": "Only sampled frames were reviewed."}]
    runner = CliRunner()
    brief = tmp_path / "brief.md"
    brief.write_text("A red opening.")
    invoke(runner, "new", "transition", "--pipeline", "demo.text", "--brief", str(brief))
    invoke(runner, "tick", "transition")
    shown = invoke(runner, "gate", "show", "transition", "g3")
    if review_issue != "defect":
        assert "Cannot judge: Opening audio" in shown
    rev = revision(shown)
    token = revision(shown, "Playback revision")
    invoke(
        runner,
        "gate",
        "playback",
        "transition",
        token,
        "opening",
        "unavailable",
        "--reason",
        "The MP4 has no sound track.",
    )
    invoke(
        runner,
        "approve",
        "transition",
        "g3",
        rev,
        "--accept-defects",
        "--reason",
        "Explicit exception for this test fixture.",
    )
    approved = invoke(runner, "gate", "show", "transition", "g3")
    assert "g3 (final): approved" in approved
    approved_rev = revision(approved)
    if review_issue == "cannot-judge":
        assert approved_rev == rev
    else:
        assert approved_rev != rev
    assert revision(approved, "Playback G3 revision") == rev
    assert revision(approved, "Playback revision") == token
    assert "opening: unavailable (not confirmed by playback with sound)" in approved
    assert "The MP4 has no sound track." in approved

    # A receipt cannot replace the bound reviewer file. Restoring its exact
    # bytes must restore both the approval and the original playback receipt.
    review_file = channel / "videos/transition/artifacts/check-script/review.json"
    original = review_file.read_bytes()
    review_file.write_bytes(original + b"\n")
    blocked = invoke(runner, "gate", "show", "transition", "g3")
    assert "g3 (final): blocked" in blocked
    handoff = runner.invoke(main, ["handoff", "transition"])
    assert handoff.exit_code == 1
    assert "Restore the approved G3 review file" in handoff.output

    review_file.write_bytes(original)
    restored = invoke(runner, "gate", "show", "transition", "g3")
    assert "g3 (final): approved" in restored
    assert revision(restored) == approved_rev
    assert revision(restored, "Playback revision") == token
    assert "opening: unavailable (not confirmed by playback with sound)" in restored
    invoke(runner, "handoff", "transition")
