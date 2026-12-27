"""Перенос времени создания дорожек в заголовки временного MP4, записанного FFmpeg."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import BinaryIO, Iterator


@dataclass(frozen=True)
class _Box:
    start: int
    end: int

    def read(self, file: BinaryIO, offset: int, length: int) -> bytes:
        if self.start + offset + length > self.end:
            raise ValueError("Поле выходит за границы блока MP4.")
        file.seek(self.start + offset)
        data = file.read(length)
        if len(data) != length:
            raise ValueError("Неполный блок MP4.")
        return data

    def children(self, file: BinaryIO, kind: bytes) -> Iterator[_Box]:
        offset = 0
        while self.start + offset < self.end:
            header = self.read(file, offset, 8)
            size = int.from_bytes(header[:4], "big")
            length = 8
            if size == 1:
                size = int.from_bytes(self.read(file, offset + 8, 8), "big")
                length = 16
            elif size == 0:
                size = self.end - self.start - offset
            end = self.start + offset + size
            if size < length or end > self.end:
                raise ValueError("Некорректный размер блока MP4.")
            if header[4:] == kind:
                yield _Box(self.start + offset + length, end)
            offset += size

    def only(self, file: BinaryIO, kind: bytes) -> _Box:
        child, = self.children(file, kind)
        return child


def _creation_seconds(value: str) -> int:
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None or instant.microsecond:
        raise ValueError("Требуется время с часовым поясом и точностью до секунды.")
    delta = instant - datetime(1904, 1, 1, tzinfo=UTC)
    return delta.days * 86400 + delta.seconds


def _set_timestamp(file: BinaryIO, header: _Box, seconds: int) -> None:
    version = header.read(file, 0, 1)[0]
    if version not in (0, 1):
        raise ValueError("Неизвестная версия заголовка дорожки MP4.")
    stamp = seconds.to_bytes(4 if version == 0 else 8, "big")
    # После версии и трёх байтов флагов идут время создания и время изменения.
    header.read(file, 4, 2 * len(stamp))
    file.seek(header.start + 4)
    file.write(stamp)


def set_track_dates(file: BinaryIO, dates: dict[bytes, str]) -> None:
    """Находит по обработчику одну дорожку каждого требуемого вида, пропуская медиаданные."""
    root = _Box(0, file.seek(0, os.SEEK_END))
    movie = root.only(file, b"moov")
    seen = set()
    for track in movie.children(file, b"trak"):
        media = track.only(file, b"mdia")
        handler = media.only(file, b"hdlr").read(file, 8, 4)
        if handler not in dates:
            continue
        if handler in seen:
            raise ValueError("Неоднозначный выбор дорожки MP4.")
        seen.add(handler)
        seconds = _creation_seconds(dates[handler])
        _set_timestamp(file, track.only(file, b"tkhd"), seconds)
        _set_timestamp(file, media.only(file, b"mdhd"), seconds)
    if seen != dates.keys():
        raise ValueError("В MP4 отсутствует требуемая дорожка.")
