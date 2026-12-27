"""Границы чтения заголовков дорожек, без декодирования видеоданных."""

from io import BytesIO

import pytest

from frame_sorter.mp4_times import set_track_dates


def _box(name: bytes, contents: bytes) -> bytes:
    return (len(contents) + 8).to_bytes(4) + name + contents


def _track(kind: bytes, header: bytes) -> bytes:
    handler = _box(b"hdlr", bytes(8) + kind)
    media = _box(b"mdia", _box(b"mdhd", header) + handler)
    return _box(b"trak", _box(b"tkhd", header) + media)


def test_extended_box_changes_only_the_two_creation_dates() -> None:
    video = _track(b"vide", bytes(12))
    header = b"\x01\0\0\0" + bytes(8) + b"modified"
    audio = _track(b"soun", header)
    start = _box(b"mdat", audio) + (1).to_bytes(4) + b"moov"
    prefix = start + (16 + len(video) + len(audio)).to_bytes(8) + video
    file = BytesIO(prefix + audio)
    set_track_dates(file, {b"soun": "1904-01-02T01:00:00+01:00"})
    expected = header[:4] + (86400).to_bytes(8) + header[12:]
    assert file.getvalue() == prefix + _track(b"soun", expected)


_TRACK = _track(b"vide", bytes(12))


@pytest.mark.parametrize("payload", [
    b"moov", b"\0\0\0\x01moov", b"\0\0\0\x07moov", b"\0\0\0\x09moov",
    _box(b"moov", _TRACK * 2), _box(b"moov", _track(b"soun", bytes(12))),
    _box(b"moov", _track(b"vide", b"\x02" + bytes(11))),
    _box(b"moov", _track(b"vide", bytes(7))),
])
def test_missing_ambiguous_or_invalid_header(payload: bytes) -> None:
    file = BytesIO(payload)
    with pytest.raises(ValueError):
        set_track_dates(file, {b"vide": "2021-10-24T12:34:56Z"})


@pytest.mark.parametrize("instant", [
    "2021-10-24", "2021-10-24T12:34:56.1Z", "1903-12-31T00:00:00Z", "2100-01-01T00:00:00Z",
])
def test_invalid_or_out_of_range_creation_time(instant: str) -> None:
    payload = bytes(4) + b"moov" + _TRACK
    file = BytesIO(payload)
    with pytest.raises((ValueError, OverflowError)):
        set_track_dates(file, {b"vide": instant})
    assert file.getvalue() == payload
