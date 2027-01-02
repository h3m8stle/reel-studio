"""Compare every recognized word from the final mix, never the preview's estimated alignment."""

import json
import os
import sys
from pathlib import Path
from subprocess import PIPE, run
from tempfile import TemporaryDirectory
from typing import TypedDict

from audio_snapshot import snapshot
from final_audio import decode_final
from plan import ENCLOSURES, NUMBER_WORDS, PUNCTUATION, MatchingText, matching_tokens, quantity_matches
from script_text import read_script
from video_format import VideoFormat, video_format

# Only protects the following unit's case. These are not new numeric equivalences.
NUMBER_ENDINGS = NUMBER_WORDS | set("mốt tư lăm ngàn triệu tỷ tỉ vạn chục nửa rưỡi bẩy".split())
PROTECTED_PREFIXES = NUMBER_ENDINGS | {"hải", "mi", "ml"}
ENCLOSURE_MARKS = set(ENCLOSURES) | set(ENCLOSURES.values()) | set("「」『』‹›")

# VNU's open /i/ examples (see README). Only the first syllable varies;
# the second is a lexical anchor, not another opportunity to substitute.
SPELLINGS = {
    ("hi", "hy", "vọng"),
    ("kĩ", "kỹ", "thuật"),
    ("lí", "lý", "luận"),
    ("mĩ", "mỹ", "thuật"),
    ("sĩ", "sỹ", "quan"),
    ("li", "ly", "ti"),
    ("lí", "lý", "nhí"),
    ("ti", "ty", "hí"),
}


def _prose_anchor(text: MatchingText, index: int) -> str | None:
    # Require running prose. An isolated pair, a label, or part of a longer
    # enclosure or measurement (including hải lý and mi li) is ambiguous.
    if index == 0 or index + 1 >= len(text.tokens):
        return None
    previous = text.tokens[index - 1].removesuffix(",")
    if not previous.isalpha() or previous.lower() in PROTECTED_PREFIXES:
        return None
    if any(start <= index + 1 and index < stop for start, stop in text.enclosures):
        return None
    # Unpaired or unparsed marks (e.g. a quote before a Unicode ellipsis)
    # leave the scope of a quotation uncertain. Do not guess.
    if any(not ENCLOSURE_MARKS.isdisjoint(token) for token in text.tokens):
        return None
    for pos in range(index - 1, -1, -1):
        token = text.tokens[pos]
        if token.lower().rstrip(PUNCTUATION) in {"tên", "nhãn", "hiệu"}:
            return None
        if token.endswith((".", "!", "?", ";")):
            break
    return text.tokens[index + 1].rstrip(PUNCTUATION)


def _same_spelling_variant(
    script: MatchingText, script_index: int, transcript: MatchingText, heard_index: int
) -> bool:
    written, heard = script.tokens[script_index], transcript.tokens[heard_index]
    anchor = _prose_anchor(script, script_index)
    if not anchor or anchor != _prose_anchor(transcript, heard_index):
        return False
    return (written, heard, anchor) in SPELLINGS or (heard, written, anchor) in SPELLINGS


class Heard(TypedDict):
    start_ms: int
    end_ms: int
    text: str


def prose(word: str, after_number: bool) -> str:
    # Never erase signs, embedded separators, unit prefixes or Vietnamese tones.
    token = word.rstrip(PUNCTUATION)
    if not token:
        raise ValueError("Cannot verify isolated punctuation against G2.")
    if after_number or not token.isalpha() or token.lower() == "ml":
        return token
    return token.lower()


def compare(expected: list[str], heard: list[str]) -> None:
    script = matching_tokens(expected)
    transcript = matching_tokens(heard)
    if not any(char.isalnum() for token in script.tokens for char in token):
        raise ValueError("No spoken words in G2.")
    try:
        spans = quantity_matches(script, transcript)
    except SystemExit as error:
        raise ValueError(f"G2 quantity: {error}") from error
    # The preview can interpolate gaps. Here even a valid quantity must consume
    # exactly the rows at the current cursor, not a later repeated instruction.
    row = 0
    after_number = False
    for i, word in enumerate(script.tokens):
        if not word:  # paired standalone enclosure
            continue
        while row < len(heard) and not transcript.tokens[row]:
            row += 1
        if row == len(heard):
            raise ValueError(f"Missing G2 word {i + 1}: {expected[i]!r}.")
        if i in spans:
            start, end = spans[i]
            if start != row:
                raise ValueError(f"Misplaced G2 quantity at word {i + 1}.")
            row = end
        else:
            if prose(word, after_number) != prose(transcript.tokens[row], after_number) and (
                after_number or i + 1 in spans or not _same_spelling_variant(script, i, transcript, row)
            ):
                raise ValueError(
                    f"G2 word {i + 1}: expected {expected[i]!r}, heard {heard[row]!r} at word {row + 1}."
                )
            row += 1
        after_number = word.lower() in NUMBER_ENDINGS or word[-1].isdigit()
    if any(transcript.tokens[row:]):
        raise ValueError(f"Extra speech after G2 at word {row + 1}: {heard[row]!r}.")


def verify_words(script: str, raw: str, duration_ms: int) -> list[Heard]:
    try:
        expected = read_script(script).spoken.split()
    except ValueError as error:
        raise ValueError(f"G2 narration: {error}") from error
    rows: object = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError("No verified speech from final audio.")
    cues: list[Heard] = []
    for index, row in enumerate(rows, 1):
        match row:
            case [str(text), int(start), int(end), p] if (
                text.strip()
                and not isinstance(start, bool)
                and not isinstance(end, bool)
                and 0 <= start < end <= duration_ms
                and (not cues or start >= cues[-1]["end_ms"])
                and isinstance(p, (int, float))
                and not isinstance(p, bool)
                and 0.50 <= p <= 1
            ):
                cues.append(Heard(text=text, start_ms=start, end_ms=end))
            case _:
                raise ValueError(
                    f"Uncertain final word {index}: require valid times and probability >= 0.50."
                )
    compare(expected, [cue["text"] for cue in cues])
    return cues


def recognize(wav: Path) -> str:
    root = Path(os.environ.get("REEL_WHISPER_HOME", ""))
    python = root / "runtime/bin/python"
    if not root.is_absolute() or not python.is_file():
        raise RuntimeError("Set REEL_WHISPER_HOME to the pinned local Whisper installation.")
    with wav.open("rb") as audio:
        result = run(
            [str(python), "-I", "-B", "--", "recognize.py"],
            cwd=Path(__file__).parent,
            shell=False,
            stdin=audio,
            stdout=PIPE,
        )
    if result.returncode:
        raise RuntimeError("Cannot verify Vietnamese speech in the final MP4. See recognizer error above.")
    return result.stdout.decode("utf-8")


def _pictures(path: Path) -> list[str] | None:
    """Hash decoded pictures without moving, dropping or duplicating frames."""
    from reel.channel import ReelError
    from reel.video_evidence import picture_time_base

    try:
        tick = picture_time_base(path)
    except ReelError:
        return None
    result = run(
        [
            *"ffmpeg -nostdin -v error -xerror -copyts -protocol_whitelist file -i".split(),
            str(path.absolute()),
            *"-map 0:V:0 -fps_mode passthrough -enc_time_base".split(),
            str(tick),
            *"-threads 1 -f framehash -".split(),
        ],
        cwd=path.parent,
        shell=False,
        capture_output=True,
        text=True,
    )
    if result.returncode or result.stderr:
        return None
    pictures: list[str] = []
    for line in result.stdout.splitlines():
        if not line.startswith("#"):
            _, _, pts, _, _, digest = line.split(",")
            if int(pts) * tick * 30 != len(pictures):
                return None
            pictures.append(digest.strip())
    return pictures


def _verified_scenes(final: Path, timing: Path, manifest: Path) -> list[tuple[str, int]] | None:
    """Prove each cut against the ordered clips, not just the total duration."""
    scenes = json.loads(timing.read_bytes())
    clips = json.loads(manifest.read_bytes())["items"]
    if not scenes or len(scenes) != len(clips):
        return None
    pictures = _pictures(final)
    if not pictures:
        return None
    verified = []
    remaining = iter(pictures)
    for scene, clip in zip(scenes, clips, strict=True):
        if scene["id"] != clip["id"]:
            return None
        with snapshot(Path(clip["path"]), final.parent) as private:
            frames = _pictures(private)
        if not frames or len(frames) != scene["data"]["frames"]:
            return None
        if any(next(remaining, None) != frame for frame in frames):
            return None
        verified.append((clip["id"], len(frames)))
    return verified if next(remaining, None) is None else None


def verify_final(
    final: Path,
    script: Path,
    *,
    max_seconds: int = VideoFormat.decoder_seconds,
    evidence: tuple[Path, Path] | None = None,
    assembly: tuple[Path, Path] | None = None,
    reuse_speech: bool = False,
) -> None:
    """Verify the final mix; the extractor also writes its review evidence."""
    with TemporaryDirectory(dir=os.environ["REEL_STAGING"]) as work, snapshot(final, Path(work)) as private:
        wav = Path(work, "decoded.wav")
        # The maker's staged final is checked before promotion; recheck picture
        # coverage in case the official final changed before evidence extraction.
        duration_ms = decode_final(private, wav, max_seconds=max_seconds, check_picture=evidence is not None)
        recognition = None
        if reuse_speech:
            from short_speech import checked_recognition

            source = script.read_bytes()
            recognition = checked_recognition(wav, source, Path(work))
            cues = verify_words(source.decode("utf-8"), recognition.rows, duration_ms)
        else:
            cues = verify_words(script.read_text(encoding="utf-8"), recognize(wav), duration_ms)
        if evidence is not None:
            from reel.video_evidence import SceneSpan, extract_evidence

            scene_spans = None
            if assembly is not None and (verified := _verified_scenes(private, *assembly)):
                scene_spans = []
                start = 0
                for scene_id, frames in verified:
                    end = start + frames
                    # Round up to the first whole millisecond at or after each frame boundary.
                    scene_spans.append(
                        SceneSpan(
                            start_ms=(start * 1000 + 29) // 30,
                            end_ms=(end * 1000 + 29) // 30,
                            target=f"draw[{scene_id}]",
                        )
                    )
                    start = end
            subtitles, destination = evidence
            timed = Path(work, "narration.json")
            timed.write_text(json.dumps(cues, ensure_ascii=False), encoding="utf-8")
            extract_evidence(private, timed, subtitles, destination, scene_spans=scene_spans)
            if recognition is not None:
                recognition.record(Path(os.environ["REEL_STAGING"], "speech.json"))


if __name__ == "__main__":
    inputs = json.loads(os.environ["REEL_INPUTS"])
    try:
        reuse = sys.argv[1:] == ["--reuse-speech"]
        profile = video_format([] if reuse else sys.argv[1:])
        verify_final(
            Path(inputs[profile.final_key]),
            Path(inputs["script"]),
            max_seconds=profile.decoder_seconds,
            reuse_speech=reuse,
            evidence=(Path(inputs["subtitles"]), Path(os.environ["REEL_STAGING"], "evidence")),
            assembly=(Path(inputs["timing"]), Path(json.loads(os.environ["REEL_COLLECTIONS"])["clip"]))
            if "timing" in inputs
            else None,
        )
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
