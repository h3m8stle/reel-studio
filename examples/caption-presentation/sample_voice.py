"""Make the sample's synthetic Vietnamese voice, not an ASR or an alignment tool."""

import subprocess
import sys
import wave
from pathlib import Path
from tempfile import TemporaryDirectory

RATE = 24_000
SAMPLE_WORDS = (
    (0, 2240, "Bạn từng thấy giọt nước đổ"),
    (2240, 3140, "ở mặt ngoài chưa?"),
    (10640, 11200, "Ta đang nói về"),
    (11200, 11800, "không khí"),
    (11800, 12260, "quanh ly."),
)


def synthesize(destination: Path) -> None:
    with TemporaryDirectory() as temporary, wave.open(str(destination), "wb") as voice:
        source = Path(temporary, "speech.aiff")
        voice.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        position = 0
        for start_ms, end_ms, text in SAMPLE_WORDS:
            subprocess.run(["say", "-v", "Linh", "-o", str(source), "--", text], shell=False, check=True)
            seconds = (end_ms - start_ms) / 1000
            duration = float(
                subprocess.check_output(
                    [
                        "ffprobe",
                        "-v",
                        "error",
                        "-show_entries",
                        "format=duration",
                        "-of",
                        "csv=p=0",
                        str(source),
                    ],
                    shell=False,
                )
            )
            speech = subprocess.check_output(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    "-i",
                    str(source),
                    "-af",
                    f"atempo={max(0.5, duration / seconds)},apad",
                    "-t",
                    str(seconds),
                    "-ar",
                    str(RATE),
                    "-ac",
                    "1",
                    "-f",
                    "s16le",
                    "-",
                ],
                shell=False,
            )
            voice.writeframesraw(bytes((start_ms - position) * (RATE // 1000) * 2))
            voice.writeframesraw(speech)
            position = end_ms


if __name__ == "__main__":
    synthesize(Path(sys.argv[1]))
