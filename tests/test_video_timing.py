"""Точные границы последнего пакета при пересборке MP4."""

from __future__ import annotations

import json
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from PIL import Image

from frame_sorter import video
from tests.test_video import _probe_payload, _stub_media_tools


def _probe(time_base: str, **duration: object) -> video._MediaProbe:
    return video._MediaProbe(
        video_stream={"index": 0, "time_base": time_base},
        video_frames=({"pts_time": "0"}, {"pts_time": "0.040", **duration}),
        audio_stream_count=0,
        audio_stream=None,
        audio_frames=(),
        reported_duration=None,
    )


@pytest.mark.parametrize("field", ["duration", "pkt_duration"])
def test_one_tick_short_of_half_up_is_rejected(field: str) -> None:
    source = _probe("1/48000", duration_time="0.040083", **{field: 1924})
    output = _probe("1/90000", duration=3607, duration_time="0.040078")
    original = video._frame_timing(source, expected_count=2, output=False)
    actual = video._frame_timing(output, expected_count=2, output=True)

    with pytest.raises(video.VideoRebuildError, match="длительность последнего кадра"):
        video._verify_last_frame_duration(original, output, actual)


@pytest.mark.parametrize("ticks", [0, 3607])
def test_output_ticks_take_priority_over_reported_seconds(ticks: int) -> None:
    source = _probe("1/90000", duration_time="0.040089")
    output = _probe("1/90000", duration=ticks, duration_time="0.040089")
    original = video._frame_timing(source, expected_count=2, output=False)
    actual = video._frame_timing(output, expected_count=2, output=True)

    with pytest.raises(video.VideoRebuildError, match="длительность последнего кадра"):
        video._verify_last_frame_duration(original, output, actual)


@pytest.mark.parametrize(
    ("base", "ticks"),
    [("0/0", 1924), ("0/1", 1924), ("1/48000", None), ("1/48000", 1924.5), ("1/48000", True)],
)
def test_unusable_ticks_fall_back_to_decimal_seconds(base: str, ticks: object) -> None:
    source = _probe(base, duration=ticks, pkt_duration_time="0.040083")
    timing = video._frame_timing(source, expected_count=2, output=False)
    assert timing.last_duration_ticks == 3607


@pytest.mark.parametrize(
    ("container_duration", "audio_index", "expected_limit"),
    [("0.040005", None, "0.040012"), ("0.500", 1, "0.500")],
    ids=["minimum-packet", "longer-audio"],
)
def test_duration_limit_includes_video_packet_and_preserves_longer_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    container_duration: str, audio_index: int | None, expected_limit: str,
) -> None:
    source = _probe("1/200000", pkt_duration="1")
    timing = video._frame_timing(source, expected_count=2, output=False)
    run = Mock()
    monkeypatch.setattr(video, "_run_command", run)
    video._run_ffmpeg(
        "ffmpeg", tmp_path / "frames.ffconcat", tmp_path / "source.mp4", tmp_path / "result.mp4",
        timing, Decimal(container_duration), None, audio_index,
    )
    command = run.call_args.args[0]
    assert Decimal(command[command.index("-t") + 1]) == Decimal(expected_limit)
    assert command[command.index("-vf") + 1] == "trim=end_frame=2"
    assert "-frames:v" not in command and "-shortest" not in command


def _packet_timing(path: Path) -> tuple[str, list[tuple[int, int]]]:
    result = subprocess.run(
        [
            video._resolve_tool("ffprobe"), "-v", "error", "-of", "json",
            "-show_entries", "stream=codec_type,time_base:packet=pts,duration", str(path),
        ],
        check=True, timeout=15, capture_output=True, encoding="utf-8",
    )
    data = json.loads(result.stdout)
    stream, = data["streams"]
    assert stream["codec_type"] == "video"
    return stream["time_base"], [(p["pts"], p["duration"]) for p in data["packets"]]


@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="Для проверки пакетов нужны FFmpeg и ffprobe.",
)
@pytest.mark.parametrize(
    ("timescale", "last_duration", "expected"),
    [(48000, 1924, 3608), (200000, 1, 1)],
    ids=["half-tick", "five-microseconds"],
)
def test_real_ffmpeg_preserves_exact_last_packet(
    tmp_path: Path, timescale: int, last_duration: int, expected: int,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    original = tmp_path / "frames.mp4"
    subprocess.run(
        [
            video._resolve_tool("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "lavfi", "-i", "color=c=black:s=96x64:r=25:d=0.08",
            "-an", "-frames:v", "2", "-c:v", "libx264", "-bf", "0",
            "-fps_mode:v", "passthrough", "-enc_time_base:v", f"1:{timescale}",
            "-video_track_timescale", str(timescale),
            "-bsf:v", rf"setts=duration=if(eq(N\,1)\,{last_duration}\,DURATION)",
            str(original),
        ],
        check=True, timeout=15,
    )
    interval = timescale // 25
    assert _packet_timing(original) == (
        f"1/{timescale}", [(0, interval), (interval, last_duration)],
    )
    before = original.read_bytes()
    for index in (1, 2):
        Image.new("RGB", (96, 64)).save(folder / f"{index}.jpg")

    result = video.rebuild_video(folder)

    assert _packet_timing(result.output_video) == ("1/90000", [(0, 3600), (3600, expected)])
    assert original.read_bytes() == before


def test_exact_stream_end_without_packet_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = {
        "index": 0, "codec_type": "video", "time_base": "1/48000",
        "duration_ts": 1924, "duration": "0.040083",
    }
    payload = {
        "format": {"format_name": "mp4"}, "streams": [stream],
        "frames": [{"stream_index": 0, "media_type": "video", "pts": 0}],
    }
    read_probe = Mock(return_value=payload)
    monkeypatch.setattr(video, "_probe_json", read_probe)
    probe = video._probe_media(Path("input.mp4"), "ffprobe", ffmpeg="ffmpeg")
    timing = video._frame_timing(probe, expected_count=1, output=False)
    assert timing.last_duration_ticks == 3608
    command = read_probe.call_args.args[0]
    assert "duration_ts" in command[command.index("-show_entries") + 1]


@pytest.mark.parametrize("last", [4447, 4448, 4449])
def test_aac_interval_at_exact_tolerance(last: int) -> None:
    probe = video._MediaProbe(
        video_stream={}, video_frames=(), audio_stream_count=1,
        audio_stream={
            "codec_name": "aac", "time_base": "1/24000", "sample_rate": "24000",
            "duration_ts": 3072, "duration": "0.128000",
        },
        audio_frames=tuple(
            {"pts": pts, "nb_samples": 1024, "duration": 1024, "duration_time": "0.042667"}
            for pts in (0, 1024, last)
        ),
        reported_duration=None,
    )
    assert (video._audio_timestamp_repair(probe) is not None) == (last > 4448)


@pytest.mark.parametrize("output_ticks", [3002, 3003])
def test_single_frame_period_rounds_half_up_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output_ticks: int,
) -> None:
    Image.new("RGB", (96, 64)).save(tmp_path / "frame.jpg")
    original = tmp_path / "original.mp4"
    original.write_bytes(b"original")
    output = tmp_path / "rebuilt.mp4"
    source = _probe_payload(["0"], duration="0.033367", audio=False)
    del source["frames"][0]["duration_time"], source["streams"][0]["duration"]
    source["streams"][0]["avg_frame_rate"] = "36000/1201"
    result = _probe_payload(["0"], duration="0.033367", audio=False)
    result["frames"][0]["duration"] = output_ticks
    commands = _stub_media_tools(monkeypatch, source, result)

    if output_ticks == 3003:
        assert video.rebuild_video(tmp_path, original, output).output_video == output
    else:
        with pytest.raises(video.VideoRebuildError, match="длительность последнего кадра"):
            video.rebuild_video(tmp_path, original, output)
        assert not output.exists()
    encoder = next(cmd for cmd in commands if "-bsf:v" in cmd)
    assert encoder[encoder.index("-bsf:v") + 1].endswith(r"\,3003\,DURATION)")
    assert original.read_bytes() == b"original"


@pytest.mark.parametrize(
    ("ticks", "seconds", "accepted"),
    [
        (3604, "0.040050", True), (3604, "0.040051", True), (3604, "0.040052", False),
        (3605, "0.040050", True), (3605, "0.040049", True), (3605, "0.040048", False),
    ],
)
def test_last_frame_tolerance_includes_both_exact_endpoints(
    ticks: int, seconds: str, accepted: bool,
) -> None:
    source = _probe("1/90000", duration=ticks)
    output = _probe("1/90000", duration_time=seconds)
    original = video._frame_timing(source, expected_count=2, output=False)
    actual = video._frame_timing(output, expected_count=2, output=True)

    if accepted:
        video._verify_last_frame_duration(original, output, actual)
    else:
        with pytest.raises(video.VideoRebuildError, match="длительность последнего кадра"):
            video._verify_last_frame_duration(original, output, actual)
