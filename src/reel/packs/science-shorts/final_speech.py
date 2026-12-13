"""Compare every recognized word from the final mix, never the preview's estimated alignment."""

import json
import os
import sys
from pathlib import Path
from subprocess import PIPE, run
from tempfile import TemporaryDirectory
from typing import TypedDict

from audio_snapshot import snapshot
from check_citations import CLAIM
from final_audio import decode_final
from plan import NUMBER_WORDS, PUNCTUATION, matching_tokens, quantity_matches
from video_format import VideoFormat, video_format

# Only protects the following unit's case. These are not new numeric equivalences.
NUMBER_ENDINGS = NUMBER_WORDS | set("mốt tư lăm ngàn triệu tỷ tỉ vạn chục nửa rưỡi bẩy".split())


class Heard(TypedDict):
    start_ms: int
    end_ms: int
    text: str


def narration(script: str) -> list[str]:
    heading = "## Narration\n"
    body, separator, _ = script.strip().partition("\n## Sources\n")
    if (
        not body.startswith(heading)
        or not separator
        or script.count(heading) != 1
        or script.count("## Sources\n") != 1
    ):
        raise ValueError("Missing or ambiguous G2 narration boundaries.")
    words = CLAIM.sub(" ", body.removeprefix(heading)).split()
    if not words:
        raise ValueError("Empty G2 narration.")
    return words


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
            if prose(word, after_number) != prose(transcript.tokens[row], after_number):
                raise ValueError(
                    f"G2 word {i + 1}: expected {expected[i]!r}, heard {heard[row]!r} at word {row + 1}."
                )
            row += 1
        after_number = word.lower() in NUMBER_ENDINGS or word[-1].isdigit()
    if any(transcript.tokens[row:]):
        raise ValueError(f"Extra speech after G2 at word {row + 1}: {heard[row]!r}.")


def verify_words(script: str, raw: str, duration_ms: int) -> list[Heard]:
    expected = narration(script)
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


def verify_final(
    final: Path,
    script: Path,
    *,
    max_seconds: int = VideoFormat.decoder_seconds,
    evidence: tuple[Path, Path] | None = None,
) -> None:
    """Maker: verify before promotion. Extractor: verify again and supply (subtitles, destination)."""
    with TemporaryDirectory(dir=os.environ["REEL_STAGING"]) as work, snapshot(final, Path(work)) as private:
        wav = Path(work, "decoded.wav")
        duration_ms = decode_final(private, wav, max_seconds=max_seconds)
        cues = verify_words(script.read_text(encoding="utf-8"), recognize(wav), duration_ms)
        if evidence is not None:
            from reel.video_evidence import extract_evidence

            subtitles, destination = evidence
            timed = Path(work, "narration.json")
            timed.write_text(json.dumps(cues, ensure_ascii=False), encoding="utf-8")
            extract_evidence(private, timed, subtitles, destination)


if __name__ == "__main__":
    inputs = json.loads(os.environ["REEL_INPUTS"])
    try:
        profile = video_format(sys.argv[1:])
        verify_final(
            Path(inputs[profile.final_key]),
            Path(inputs["script"]),
            max_seconds=profile.decoder_seconds,
            evidence=(Path(inputs["subtitles"]), Path(os.environ["REEL_STAGING"], "evidence")),
        )
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
