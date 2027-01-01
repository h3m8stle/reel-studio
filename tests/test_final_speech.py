import json
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner
from test_cross_review import reviewer_stage
from test_science_shorts import ShortAdapter, seed_recording

from reel.agents import AGENT_ADAPTERS
from reel.cli import main

PACK = Path(__file__).resolve().parents[1] / "src/reel/packs/science-shorts"


def test_snapshot_keeps_verified_bytes_and_rejects_links(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(PACK))
    from audio_snapshot import snapshot

    media = tmp_path / "official.mp4"
    media.write_bytes(b"original")
    with snapshot(media, tmp_path) as private:
        media.write_bytes(b"replacement")
        assert private.read_bytes() == b"original"
    assert not private.exists()
    link = tmp_path / "link"
    link.symlink_to(media)
    with pytest.raises(ValueError, match="regular media"):
        with snapshot(link, tmp_path):
            pytest.fail("followed symlink")


def script(text):
    return f"## Narration\n{text} [C1]\n\n## Sources\n- [C1] Source"


def rows(text):
    return [[word, i * 100, i * 100 + 90, 0.5] for i, word in enumerate(text.split())]


@pytest.fixture
def compare(monkeypatch):
    monkeypatch.syspath_prepend(str(PACK))
    from final_speech import verify_words

    return verify_words


def test_final_speech_ignores_a_commented_sources_heading_and_list_markup(compare):
    text = script("1) Hơi nước ngưng tụ.\n---\n<!--\n## Sources\n-->\nNước đọng thành giọt.")
    words = rows("Hơi nước ngưng tụ. Nước đọng thành giọt.")
    assert compare(text, json.dumps(words), 2000) == [
        dict(text=word, start_ms=start, end_ms=end) for word, start, end, _ in words
    ]


@pytest.mark.parametrize(
    ("narration", "spoken"),
    [
        ("Trong ly có 2 giọt[C1].", "Trong ly có 2 giọt."),
        ("Trong ly có 2 giọt [C1].", "Trong ly có 2 giọt."),
        ("Trong ly có 2 giọt.[C1]“Nước ngưng tụ.”", "Trong ly có 2 giọt. “Nước ngưng tụ.”"),
        ("Trong ly có 2 giọt<!-- ghi chú -->. [C1]", "Trong ly có 2 giọt."),
        ("Trong ly có 2 giọt [C1]<!-- ghi\nchú -->.", "Trong ly có 2 giọt."),
    ],
    ids=["attached-marker", "spaced-marker", "opening-quote", "comment-before-stop", "multiline-comment"],
)
def test_final_speech_preserves_words_around_editorial_markup(compare, narration, spoken):
    text = f"## Narration\n{narration}\n\n## Sources\n- [C1] Source"
    words = rows(spoken)
    assert compare(text, json.dumps(words), 2000) == [
        dict(text=word, start_ms=start, end_ms=end) for word, start, end, _ in words
    ]


@pytest.mark.parametrize("heard", ["không phẩy năm mi li lít", "0 .5 mL", "0.5 mL"])
def test_only_verified_readings_and_actual_words_in_evidence(compare, heard):
    words = rows(f"ĐO {heard} nước!")
    cues = compare(script("Đo (0.5 mL) nước."), json.dumps(words), 2000)
    assert cues == [dict(text=text, start_ms=start, end_ms=end) for text, start, end, _ in words]


@pytest.mark.parametrize(
    ("expected", "heard"),
    [
        ("Có nước", "Có nươc"),
        ("Có nước", "Có nhiều nước"),
        ("Không có nước", "Có nước"),
        ("Nước lạnh", "Lạnh nước"),
        ("Gọi là (rain). Đi tiếp.", "Gọi là. Đi tiếp."),
        ("Gọi là (rain). Đi tiếp.", "Gọi là snow. Đi tiếp."),
        ("Gọi là (rain). Đi tiếp.", "Gọi là. Đi tiếp. Rain."),
        ("Gọi là (rain). Đi tiếp.", "Gọi là rain rain. Đi tiếp."),
        ("A A", "A"),
        ("A", "A A"),
        ("0.5 mL", "05 mL"),
        ("2 mL", "mười hai mi li lít"),
        ("2 mL", "hai lít"),
        ("2 mL", "2 ML"),
        ("2 mL", "-2 mL"),
        ("12 mL", "mười hai mi li lít"),
        ("0.5 mL", "0 .6 mL"),
        ("Đo 2 mL rồi đo", "Đo rồi đo 2 mL"),
        ("2 mL", "“2” mL"),
        ("Tăng 5%", "Tăng 5"),
        ("hai mW", "hai MW"),
        ("hai mươi lăm mW", "hai mươi lăm MW"),
        ("hai mg", "hai Mg"),
        ("hai m", "hai M"),
        ("“”", "“”"),
        ("Rót 2 mL", "Rót"),
        ("Không đổi", "Không đổi 1"),
        ("Một hai", "Một-hai"),
    ],
)
def test_inexact_speech_blocks(compare, expected, heard):
    with pytest.raises(ValueError, match="G2"):
        compare(script(expected), json.dumps(rows(heard)), 2000)


@pytest.mark.parametrize(
    ("expected", "heard"),
    [
        ("Tôi hi vọng", "Tôi hy vọng."),
        ("Vì vậy, hi vọng ấy vẫn còn", "Vì vậy hy vọng ấy vẫn còn"),
        ("Học kỹ thuật", "Học kĩ thuật"),
        ("Về lí luận", "Về lý luận"),
        ("Học mĩ thuật", "Học mỹ thuật"),
        ("Các sĩ quan", "Các sỹ quan"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly ti!"),
        ("Nói thật lí nhí", "Nói thật lý nhí"),
        ("Đôi mắt ti hí", "Đôi mắt ty hí"),
    ],
)
def test_spelling_variants_preserve_heard_words_and_times(compare, expected, heard):
    words = rows(heard)
    assert compare(script(expected), json.dumps(words), 2000) == [
        dict(text=text, start_ms=start, end_ms=end) for text, start, end, _ in words
    ]


@pytest.mark.parametrize(
    ("expected", "heard"),
    [
        ("Chữ nhỏ li ti", "Chữ nhỏ lý ti"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly tí"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly ty"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly, ti"),
        ("Chữ nhỏ li, ti", "Chữ nhỏ ly ti"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly-ti"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly rất ti"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly ti ti"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly Ti"),
        ("Chữ nhỏ li ti", "Chữ nhỏ Ly ti"),
        ("Chữ nhỏ Li ti", "Chữ nhỏ ly ti"),
        ("Tên Mĩ Thuật", "Tên Mỹ Thuật"),
        ("Bạn Vi", "Bạn Vy"),
        ("Chữ nhỏ li ti quá", "Chữ “nhỏ ly ti quá”"),
        ("Tên mĩ thuật", "Tên mỹ thuật"),
        ("Tên là mĩ thuật", "Tên là mỹ thuật"),
        ("Sản phẩm có tên là li ti", "Sản phẩm có tên là ly ti"),
        ("Đọc “chữ nhỏ li ti thôi”…", "Đọc “chữ nhỏ ly ti thôi”…"),
        ("Đọc 「chữ nhỏ li ti thôi」", "Đọc 「chữ nhỏ ly ti thôi」"),
        ("Đọc (chữ nhỏ li ti thôi)", "Đọc chữ nhỏ ly ti thôi"),
        ("Đọc “li” ti", "Đọc ly ti"),
        ("Chữ nhỏ li ti", "Chữ nhỏ ly “ti”"),
        ("li ti", "ly ti"),
        ("Cái li", "Cái ly"),
        ("Đôi tai", "Đôi tay"),
        ("Hai li ti", "Hai ly ti"),
        ("2 li ti", "2 ly ti"),
        ("Một hải lí luận", "Một hải lý luận"),
        ("Đo mi li lít", "Đo mi ly lít"),
        ("Đo 2 mL thấy hạt li ti", "Đo 2 ML thấy hạt ly ti"),
        ("Không thấy hạt li ti", "Thấy hạt ly ti"),
        ("Thấy hạt li ti", "Không thấy hạt ly ti"),
        ("Hạt li ti trong chất lỏng", "Hạt ly ti trong chất lòng"),
    ],
)
def test_spelling_never_repairs_ambiguous_or_changed_speech(compare, expected, heard):
    with pytest.raises(ValueError, match="G2"):
        compare(script(expected), json.dumps(rows(heard)), 3000)


@pytest.mark.parametrize("bad", ["Nước", "## Narration\nNước", "Nước\n## Sources\n", script("")])
def test_missing_g2_boundaries_block(compare, bad):
    with pytest.raises(ValueError, match="G2"):
        compare(bad, json.dumps(rows("Nước")), 1000)


@pytest.mark.parametrize(
    "bad",
    [
        ["hai", 100, 200],
        ["hai", 100, 200, 0.4999],
        ["hai", 100, 200, float("nan")],
        ["hai", 100, 200, True],
        ["hai", 100, 200, 1.01],
        ["hai", 100, 100, 1],
        ["hai", 89, 200, 1],
        ["hai", 100, 201, 1],
        ["hai", True, 150, 1],
        ["", 100, 200, 1],
    ],
)
def test_uncertain_word_names_position(compare, bad):
    with pytest.raises(ValueError, match="word 2"):
        compare(script("Một hai"), json.dumps([*rows("Một"), bad]), 200)


TOOLS = [
    "final_audio.py",
    "audio_snapshot.py",
    "final_speech.py",
    "recognize.py",
    "plan.py",
    "script_text.py",
    "voice.py",
]

MAKER = """
import json, os, subprocess
from pathlib import Path
from final_audio import normalize_voice
from final_speech import verify_final
from tempfile import TemporaryDirectory

inputs = json.loads(os.environ['REEL_INPUTS'])
final = Path(os.environ['REEL_STAGING'], 'final.mp4')
with TemporaryDirectory(dir=final.parent) as work:
    voice = Path(work, 'voice.wav')
    normalize_voice(Path(inputs['voice']), voice)
    subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','color=s=32x32:r=2:d=3',
                    '-i',str(voice),'-c:v','mpeg4','-c:a','aac',str(final)], check=True)
    verify_final(final, Path(inputs['script']))
"""

# This runtime can only distinguish the two takes by listening to the decoded PCM.
RUNTIME = """#!/usr/bin/env python3
import array, json, sys, wave
with wave.open(sys.stdin.buffer, 'rb') as stream:
    assert stream.getsampwidth() == 4
    pcm = array.array('i', stream.readframes(stream.getframerate()))
hz = sum(a < 0 <= b for a,b in zip(pcm, pcm[1:]))
assert 420 < hz < 460 or 860 < hz < 900, hz
print(json.dumps([['Rót',0,500,1],['hai' if hz < 600 else 'ba',500,1000,0.95],
                  ['mi',1000,1300,1],['li',1300,1500,1],['lít.',1500,2100,1]]))
"""


def invoke(*args, ok=True):
    result = CliRunner().invoke(main, args)
    assert (result.exit_code == 0) == ok, (result.output, result.exception)
    return result.output


def ffmpeg(directory, *args):
    subprocess.run(["ffmpeg", "-v", "error", *args], cwd=directory, shell=False, check=True)


@pytest.fixture
def audio_channel(channel, tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg required")
    invoke("pack", "add", "science-shorts")
    pack = channel / "packs/science-shorts"
    manifest = pack / "pack.yaml"
    graph = yaml.safe_load(manifest.read_text())
    stages = graph["pipelines"]["short"]["stages"]
    # Keep the real G2 and take import; substitute a tiny video maker for the rest.
    del stages[next(i for i, stage in enumerate(stages) if stage["id"] == "plan") :]
    graph["checks"] = {"script-citations": graph["checks"]["script-citations"]}
    (pack / "make.py").write_text(MAKER)
    (pack / "captions.srt").write_text("1\n00:00:00,000 --> 00:00:02,100\nRót 2 mL.\n")
    judge = reviewer_stage()
    judge.update(id="judge", needs=["evidence"], produces={"verdict": {"path": "review.json"}})
    judge["rubric"]["targets"] = ["final"]
    stages.extend(
        [
            dict(
                id="captions",
                executor="command",
                needs=["script"],
                uses=["captions.srt"],
                command=["sh", "-c", 'cp captions.srt "$REEL_STAGING/captions.srt"'],
                produces={"subtitles": {"path": "captions.srt"}},
            ),
            dict(
                id="final",
                executor="command",
                needs=["voice", "script", "subtitles"],
                params=["recording_sha256"],
                uses=[*TOOLS, "make.py"],
                command=[sys.executable, "-B", "make.py"],
                gate="g3",
                review=["extract", "judge"],
                produces={"final": {"path": "final.mp4", "media": True}},
            ),
            dict(
                id="extract",
                executor="command",
                needs=["final", "script", "subtitles"],
                uses=TOOLS,
                command=[sys.executable, "-B", "final_speech.py"],
                produces={"evidence": {"path": "evidence", "media": True}},
            ),
            judge,
        ]
    )
    graph["checks"]["audio"] = dict(
        artifact="final",
        command=[sys.executable, "-B", "final_audio.py"],
        uses=["final_audio.py", "audio_snapshot.py", "voice.py"],
    )
    manifest.write_text(yaml.safe_dump(graph))
    adapter = ShortAdapter()
    monkeypatch.setitem(AGENT_ADAPTERS, "codex", adapter)
    brief = tmp_path / "brief.md"
    brief.write_text("Measure water.")
    invoke("check")
    invoke("new", "cold-glass", "--pipeline", "science-shorts.short", "--brief", str(brief))
    _, _, video, _ = seed_recording(channel, CliRunner(), adapter, tmp_path, monkeypatch, "Rót 2 mL. [C1]")
    runtime = tmp_path / "runtime/bin/python"
    runtime.parent.mkdir(parents=True)
    runtime.write_text(RUNTIME)
    runtime.chmod(0o755)
    monkeypatch.setenv("REEL_WHISPER_HOME", str(tmp_path))
    return video, adapter.judge, pack


def take(tmp_path, video, hz):
    ffmpeg(tmp_path, "-f", "lavfi", "-i", f"sine=f={hz}:d=3:r=48000", "take.wav")
    wav = tmp_path / "take.wav"
    digest = sha256(wav.read_bytes()).hexdigest()
    wav.rename(tmp_path / f"{digest}.wav")
    (video / "video.yaml").write_text(
        f'pipeline: science-shorts.short\nparams:\n  recording_sha256: "{digest}"\n'
    )


def test_replaced_audio_with_same_srt_cannot_reuse_evidence(audio_channel, tmp_path):
    video, judge, _ = audio_channel
    take(tmp_path, video, 440)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    artifacts = video / "artifacts"
    evidence = artifacts / "extract/evidence"
    heard = evidence / "narration.json"
    original = heard.read_bytes()
    assert json.loads(original)[1] == {"text": "hai", "start_ms": 500, "end_ms": 1000}
    assert "Rót 2 mL." in (evidence / "subtitles.srt").read_text()
    final = artifacts / "final/final.mp4"
    tone = ["-f", "lavfi", "-i", "sine=f=880:d=3:r=48000"]
    streams = ["-map", "0:v", "-map", "1:a", "-c:v", "copy"]
    mix = ["-af", "loudnorm=I=-12:TP=-2", "-ar", "48000", "-c:a", "aac"]
    ffmpeg(tmp_path, "-i", str(final), *tone, *streams, *mix, "changed.mp4")
    (tmp_path / "changed.mp4").replace(final)
    failed = invoke("tick", video.name, ok=False)
    assert "extract" in failed
    assert "G2 quantity" in failed
    assert heard.read_bytes() == original
    assert len(judge.calls) == 1


def test_replaced_picture_cannot_produce_fresh_evidence(audio_channel, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(PACK))
    from final_speech import verify_final

    video, _, _ = audio_channel
    take(tmp_path, video, 440)
    assert "Waiting for gate 'g3'" in invoke("tick", video.name)
    artifacts = video / "artifacts"
    final = artifacts / "final/final.mp4"
    ffmpeg(
        tmp_path,
        "-i",
        str(final),
        "-vf",
        "trim=duration=2",
        "-c:v",
        "mpeg4",
        "-c:a",
        "copy",
        "truncated.mp4",
    )
    (tmp_path / "truncated.mp4").replace(final)
    monkeypatch.setenv("REEL_STAGING", str(tmp_path))
    destination = tmp_path / "evidence"
    with pytest.raises(ValueError, match="Picture coverage ends"):
        verify_final(
            final,
            artifacts / "script/script.md",
            evidence=(artifacts / "captions/captions.srt", destination),
        )
    assert not destination.exists()


def test_wrong_spoken_quantity_never_promotes(audio_channel, tmp_path):
    video, judge, _ = audio_channel
    take(tmp_path, video, 880)
    assert "G2 quantity" in invoke("tick", video.name, ok=False)
    assert not (video / "artifacts/final/final.mp4").exists()
    assert not judge.calls


def test_artifact_check_blocks_damage_after_speech_verification(audio_channel, tmp_path):
    video, judge, pack = audio_channel
    take(tmp_path, video, 440)
    (pack / "make.py").write_text(
        MAKER
        + """
    damaged = Path(work, 'damaged.mp4')
    subprocess.run(['ffmpeg','-v','error','-i',str(final),'-c:v','copy','-af','volume=0.1',
                    str(damaged)], check=True)
    damaged.replace(final)
"""
    )
    failed = invoke("tick", video.name, ok=False)
    assert "did not pass" in failed
    assert "LUFS" in failed
    assert not (video / "artifacts/final/final.mp4").exists()
    assert not judge.calls


@pytest.mark.parametrize(
    ("change", "reason"), [("[]", "No verified speech"), ("[['Rót',0,500,0.49]]", "word 1")]
)
def test_no_reliable_voice_never_promotes(audio_channel, tmp_path, change, reason):
    video, judge, _ = audio_channel
    take(tmp_path, video, 440)
    (tmp_path / "runtime/bin/python").write_text(
        RUNTIME.partition("print(")[0] + f"print(json.dumps({change}))"
    )
    assert reason in invoke("tick", video.name, ok=False)
    assert not (video / "artifacts/final/final.mp4").exists()
    assert not judge.calls
