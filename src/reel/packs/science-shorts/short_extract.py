"""Verify the current Short mix and bind reusable recognition to promoted evidence."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from audio_snapshot import snapshot
from final_audio import decode_final
from final_speech import _verified_scenes, verify_words
from short_speech import checked_recognition

from reel.video_evidence import SceneSpan, extract_evidence


def verify_short(final: Path, script: Path, *, review: dict[str, str] | None = None) -> None:
    staging = Path(os.environ["REEL_STAGING"])
    with TemporaryDirectory(dir=staging) as directory, snapshot(final, Path(directory)) as private:
        work = Path(directory)
        wav = work / "decoded.wav"
        duration_ms = decode_final(private, wav, check_picture=review is not None)
        source = script.read_bytes()
        recognition = checked_recognition(wav, source, work)
        cues = verify_words(source.decode("utf-8"), recognition.rows, duration_ms)
        if review is None:
            return
        clips = Path(json.loads(os.environ["REEL_COLLECTIONS"])["clip"])
        scene_spans = None
        if verified := _verified_scenes(private, Path(review["timing"]), clips):
            scene_spans = []
            start = 0
            for scene_id, frames in verified:
                end = start + frames
                scene_spans.append(
                    SceneSpan(
                        start_ms=(start * 1000 + 29) // 30,
                        end_ms=(end * 1000 + 29) // 30,
                        target=f"draw[{scene_id}]",
                    )
                )
                start = end
        timed = work / "narration.json"
        timed.write_text(json.dumps(cues, ensure_ascii=False), encoding="utf-8")
        extract_evidence(
            private, timed, Path(review["subtitles"]), staging / "evidence", scene_spans=scene_spans
        )
        recognition.record(staging / "speech.json")


if __name__ == "__main__":
    inputs = json.loads(os.environ["REEL_INPUTS"])
    try:
        verify_short(Path(inputs["final"]), Path(inputs["script"]), review=inputs)
    except (OSError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
