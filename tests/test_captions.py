import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from reel.captions import CaptionRevisionInputs, CaptionTrack
from reel.channel import ReelError

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/caption-presentation/sample.json"
RECIPE = CaptionRevisionInputs(layout="a" * 64, speech="b" * 64, renderer="c" * 64)


def test_caption_presentation_keeps_phrases_and_a_complete_separate_export():
    track = CaptionTrack.model_validate_json(EXAMPLE.read_bytes())
    stable = track.present("stable", inputs=RECIPE)
    timed = track.present("emphasis", inputs=RECIPE)

    assert [(cue.start_ms, cue.end_ms, cue.lines, cue.emphasis) for cue in stable.cues] == [
        (0, 3140, ("Bạn từng thấy giọt nước đổ", "ở mặt ngoài chưa?"), None),
        (10640, 12260, ("Ta đang nói về", "không khí quanh ly."), None),
    ]
    assert [(cue.start_ms, cue.end_ms) for cue in timed.cues] == [
        (0, 3140),
        (10640, 11200),
        (11200, 11800),
        (11800, 12260),
    ]
    assert timed.cues[0] == stable.cues[0]
    assert all(cue.lines == ("Ta đang nói về", "không khí quanh ly.") for cue in timed.cues[1:])
    assert timed.cues[1].emphasis is timed.cues[3].emphasis is None
    assert (emphasis := timed.cues[2].emphasis) is not None
    assert timed.cues[2].lines[emphasis.line][emphasis.start : emphasis.end] == "không khí"
    assert track.to_srt() == (
        "1\n00:00:00,000 --> 00:00:03,140\nBạn từng thấy giọt nước đổ\nở mặt ngoài chưa?\n\n"
        "2\n00:00:10,640 --> 00:00:12,260\nTa đang nói về\nkhông khí quanh ly.\n"
    )


@pytest.mark.parametrize(
    "timing",
    [
        {},
        {"start_ms": 200},
        {"start_ms": 90, "end_ms": 300},
        {"start_ms": 400, "end_ms": 400},
        {"start_ms": 400, "end_ms": 601},
    ],
)
def test_missing_or_unusable_timing_leaves_the_whole_phrase_stable(timing):
    track = CaptionTrack.model_validate(
        {
            "source": [{"start_ms": 100, "end_ms": 600, "text": "まだ、日本語です。"}],
            "groups": [{"cue_count": 1, "targets": [{"start": 3, "end": 6, "trusted": True, **timing}]}],
        }
    )
    presentation = track.present("emphasis", inputs=RECIPE)
    (cue,) = presentation.cues
    assert (cue.start_ms, cue.end_ms, cue.lines, cue.emphasis) == (100, 600, ("まだ、日本語です。",), None)


def test_grouping_rejects_a_split_inside_pack_declared_semantic_span():
    source = json.loads(EXAMPLE.read_bytes())
    source["groups"][0]["breaks"] = [32]
    with pytest.raises(ValidationError, match="cannot split a protected"):
        CaptionTrack.model_validate(source)


def test_source_overlap_and_combining_mark_splits_are_invalid():
    source = json.loads(EXAMPLE.read_bytes())
    source["source"][1]["start_ms"] = 2659
    with pytest.raises(ValidationError, match="cannot overlap"):
        CaptionTrack.model_validate(source)
    with pytest.raises(ValidationError, match="cannot split a combining sequence"):
        CaptionTrack.model_validate(
            {
                "source": [{"start_ms": 0, "end_ms": 1000, "text": "a\u0301 a"}],
                "groups": [{"cue_count": 1, "breaks": [1]}],
            }
        )


@pytest.mark.parametrize("overlap", [False, True])
def test_multiple_targets_use_speech_order_or_stay_stable_if_they_overlap(overlap):
    track = CaptionTrack.model_validate(
        {
            "source": [{"start_ms": 0, "end_ms": 1000, "text": "hello now"}],
            "groups": [
                {
                    "cue_count": 1,
                    "targets": [
                        {
                            "start": 6,
                            "end": 9,
                            "start_ms": 250 if overlap else 600,
                            "end_ms": 800,
                            "trusted": True,
                        },
                        {"start": 0, "end": 5, "start_ms": 200, "end_ms": 300, "trusted": True},
                    ],
                }
            ],
        }
    )
    cues = track.present("emphasis", inputs=RECIPE).cues
    emphasized = [(cue.start_ms, cue.end_ms, cue.emphasis.start) for cue in cues if cue.emphasis]
    assert emphasized == ([] if overlap else [(200, 300, 0), (600, 800, 6)])
    assert all(cue.lines == ("hello now",) for cue in cues)
    if overlap:
        assert [(cue.start_ms, cue.end_ms) for cue in cues] == [(0, 1000)]


def test_preview_revision_expires_on_source_timing_style_layout_speech_or_renderer_change(tmp_path):
    source = json.loads(EXAMPLE.read_bytes())
    track = CaptionTrack.model_validate(source)
    movie = tmp_path / "preview.mp4"
    movie.write_bytes(b"the renderer's reviewed movie")
    stamp = movie.with_name("revision.json")
    track.present("stable", inputs=RECIPE).record_preview(movie, stamp)
    assert track.present("stable", inputs=RECIPE).verify_preview(movie, stamp) == movie

    source["source"][0]["end_ms"] = 2600
    changed_source = CaptionTrack.model_validate(source)
    timing_only = json.loads(EXAMPLE.read_bytes())
    timing_only["groups"][1]["targets"][0]["start_ms"] = 11500
    changed_timing = CaptionTrack.model_validate(timing_only)
    for presentation in (
        changed_source.present("stable", inputs=RECIPE),
        changed_timing.present("stable", inputs=RECIPE),
        track.present("emphasis", inputs=RECIPE),
        *(
            track.present(
                "stable", inputs=CaptionRevisionInputs.model_validate(RECIPE.model_dump() | {key: "d" * 64})
            )
            for key in ("layout", "speech", "renderer")
        ),
    ):
        with pytest.raises(ReelError, match="Caption preview is stale"):
            presentation.verify_preview(movie, stamp)

    movie.write_bytes(b"a different movie")
    with pytest.raises(ReelError, match="preview media differs"):
        track.present("stable", inputs=RECIPE).verify_preview(movie, stamp)
    for invalid in (
        "[]",
        '{"caption_revision": 7}',
        json.dumps({"extra": 1, **json.loads(stamp.read_text())}),
    ):
        stamp.write_text(invalid)
        with pytest.raises(ReelError, match="Invalid caption preview stamp"):
            track.present("stable", inputs=RECIPE).verify_preview(movie, stamp)
    with pytest.raises(ReelError, match="Unknown caption presentation style"):
        track.present("other", inputs=RECIPE)
