"""Settings fingerprinted only by the Long commands that consume them."""

from video_format import Layout, VideoFormat


def long_format() -> VideoFormat:
    # Leave room for encoding up to 210s. Decoder headroom does not relax that check.
    return VideoFormat(
        name="Long",
        layout=Layout(1920, 1080, 20, 40, 1040, 422, 840),
        min_take_seconds=150,
        max_take_seconds=209,
        decoder_seconds=211,
        final_key="long-final",
    )
