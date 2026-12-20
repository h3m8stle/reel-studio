"""Install one complete sample pack into a disposable channel."""

import argparse
import sys
from pathlib import Path
from shutil import copy2, copytree
from tempfile import TemporaryDirectory

from reel.channel import ReelError, channel_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel", type=Path)
    parser.add_argument("pack", choices=("caption-portrait", "caption-landscape"))
    parser.add_argument("voice", type=Path, help="WAV generated with sample_voice.py or a matching recording")
    args = parser.parse_args()
    examples = Path(__file__).resolve().parent
    channel = args.channel.resolve(strict=True)
    voice = args.voice.resolve(strict=True)
    packs = channel_path(channel, channel / "packs")
    packs.mkdir(exist_ok=True)
    destination = packs / args.pack
    if destination.exists() or destination.is_symlink():
        raise ReelError(f"Example pack is already installed: {destination}.")
    with TemporaryDirectory(dir=packs) as temporary:
        incoming = Path(temporary, args.pack)
        copytree(examples / args.pack, incoming)
        copy2(examples / "caption_video.py", incoming)
        copy2(voice, incoming / "voice.wav")
        incoming.rename(destination)


if __name__ == "__main__":
    try:
        main()
    except (ReelError, OSError) as error:
        sys.exit(f"Cannot install caption example: {error}")
