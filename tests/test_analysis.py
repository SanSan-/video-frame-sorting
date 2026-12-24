from __future__ import annotations

import csv
import json
import math
from pathlib import Path

import pytest
import numpy as np
from PIL import ExifTags, Image

from frame_sorter import analysis
from frame_sorter.analysis import _adjacent_costs, _find_disruptive_returns
from frame_sorter.exceptions import ValidationError
from frame_sorter.models import AnalysisSettings
from frame_sorter.service import analyze_folder, apply_rename, preview_rename


@pytest.mark.parametrize(("step", "order"), [(-1, "0213"), (0, "0123"), (1, "0123")])
def test_exact_bypass_threshold_for_jpeg(tmp_path: Path, step: int, order: str) -> None:
    # Нижние четыре строки дают шаг 1/9. При step=0 обход 67/3 равен 3/4 от 268/9.
    levels = [(0, 0), (28, 44), (0, 0), (49, 77 + step)]
    for index, (level, bottom) in enumerate(levels):
        image = Image.new("L", (64, 36), level)
        image.paste(bottom, (0, 32, 64, 36))
        image.save(tmp_path / f"F_{index}.jpg", quality=100)

    result = analyze_folder(tmp_path)

    assert result.duplicate_count == int(step < 0)
    with result.csv_path.open(encoding="utf-8", newline="") as stream:
        assert [row["source_filename"] for row in csv.DictReader(stream)] == [
            f"F_{index}.jpg" for index in order
        ]


def test_analysis_creates_two_column_csv_and_groups_return(
    frame_directory: Path, tmp_path: Path
) -> None:
    output = tmp_path / "план.csv"

    result = analyze_folder(frame_directory, output_csv=output)

    assert result.frame_count == 12
    assert result.duplicate_count >= 1
    assert result.total_cost_after < result.total_cost_before
    with output.open("r", encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0].keys() == {"position", "source_filename"}
    assert len(rows) == 12
    assert [int(row["position"]) for row in rows] == list(range(12))
    assert len({row["source_filename"] for row in rows}) == 12
    names = [row["source_filename"] for row in rows]
    source_position = names.index("VID_20260813_120000_00001.jpg")
    duplicate_position = names.index("VID_20260813_120000_00008.jpg")
    assert duplicate_position == source_position + 1
    assert output.read_bytes()[:3] != b"\xef\xbb\xbf"

    metadata = json.loads(output.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert metadata["frame_count"] == 12
    assert metadata["summary"]["duplicate_count"] >= 1
    assert len(metadata["snapshot"]) == 12


@pytest.mark.parametrize(
    ("repeated", "returned", "orientation", "order"),
    [
        ((0, 0, 0), (0, 0, 0), 1, [0, 1, 2, 4, 3, 5]),
        ((0, 0, 0), (0, 0, 0), 6, [0, 4, 1, 2, 3, 5]),
        ((255, 0, 0), (76, 76, 76), 1, [0, 4, 1, 2, 3, 5]),
    ],
)
def test_return_preserves_source_order_only_for_identical_pixels(
    tmp_path: Path,
    repeated: tuple[int, int, int],
    returned: tuple[int, int, int],
    orientation: int,
    order: list[int],
) -> None:
    bright = (100, 100, 100) if repeated == returned else (200, 200, 200)
    colors = [repeated, repeated, repeated, bright, returned, bright]
    paths = [tmp_path / f"frame_{index:05d}.jpg" for index in range(len(colors))]
    for index, color in enumerate(colors):
        exif = Image.Exif()
        exif[ExifTags.Base.Orientation] = orientation if index == 4 else 1
        Image.new("RGB", (32, 24), color).save(
            paths[index], quality=100, exif=exif, comment=str(index).encode("ascii")
        )
    assert paths[0].read_bytes() != paths[4].read_bytes()

    result = analyze_folder(tmp_path)

    with result.csv_path.open(encoding="utf-8", newline="") as stream:
        names = [row["source_filename"] for row in csv.DictReader(stream)]
    assert names == [paths[index].name for index in order]
    metadata = json.loads(result.metadata_path.read_text(encoding="utf-8"))
    assert [(m["source_index"], m["duplicate_index"]) for m in metadata["matches"]] == [(0, 4)]
    assert metadata["summary"]["moved_count"] == result.moved_count == sum(
        position != source for position, source in enumerate(order)
    )


def test_analysis_emits_monotonic_terminal_progress(
    frame_directory: Path, tmp_path: Path
) -> None:
    events: list[dict[str, object]] = []

    analyze_folder(
        frame_directory,
        output_csv=tmp_path / "events.csv",
        emit_event=events.append,
    )

    assert events[0]["phase"] == "loading"
    assert events[-1]["phase"] == "completed"
    assert events[-1]["processed"] == 12


@pytest.mark.parametrize(
    "bypass_ratio",
    [0.0, 1.0, -0.1, 1.1, math.nan, math.inf, -math.inf],
)
def test_analysis_rejects_bypass_ratio_outside_finite_open_interval(
    frame_directory: Path,
    tmp_path: Path,
    bypass_ratio: float,
) -> None:
    settings = AnalysisSettings(bypass_ratio=bypass_ratio)

    with pytest.raises(ValidationError, match="Коэффициент обхода"):
        analyze_folder(
            frame_directory,
            output_csv=tmp_path / "invalid-ratio.csv",
            settings=settings,
        )


@pytest.mark.parametrize("settings", [{"jump_multiplier": 3}, {"strict_return_lags": (6,)}])
def test_v3_rejects_other_parameters(frame_directory: Path, settings: dict) -> None:
    with pytest.raises(ValidationError, match="local-return-v3"):
        analyze_folder(frame_directory, settings=settings)
    assert not list(frame_directory.glob("frame-sort-plan.*"))


def test_csv_symlink_cannot_replace_jpeg(frame_directory: Path) -> None:
    source = next(frame_directory.glob("*.jpg"))
    original = source.read_bytes()
    link = frame_directory / "result.csv"
    try:
        link.symlink_to(source)
    except OSError as exc:
        pytest.skip(f"Нет разрешения на создание ссылки: {exc}")

    with pytest.raises(ValidationError, match="ссылк"):
        analyze_folder(frame_directory, output_csv=link)

    assert source.read_bytes() == original
    assert link.is_symlink()
    assert not link.with_suffix(".meta.json").exists()


def test_overlapping_publications_reject_mixed_pair(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = analysis.atomic_write_text

    def publish_another_order(path: Path, text: str) -> None:
        write(path, text)
        monkeypatch.setattr(analysis, "atomic_write_text", write)
        monkeypatch.setattr(analysis, "_find_disruptive_returns", lambda *a, **kw: [])
        other = analyze_folder(frame_directory)
        assert other.csv_path.read_text(encoding="utf-8") != text

    monkeypatch.setattr(analysis, "atomic_write_text", publish_another_order)
    result = analyze_folder(frame_directory)
    for operation in (preview_rename, apply_rename):
        with pytest.raises(ValidationError, match="CSV изменился"):
            operation(frame_directory, result.csv_path)
    assert not (frame_directory / ".frame-sort-state").exists()


def test_analysis_reports_corrupt_jpeg_as_validation_error(
    frame_directory: Path, tmp_path: Path
) -> None:
    corrupt = frame_directory / "VID_20260813_120000_00003.jpg"
    corrupt.write_bytes(b"not-a-jpeg")

    with pytest.raises(ValidationError, match="Не удалось декодировать"):
        analyze_folder(frame_directory, output_csv=tmp_path / "corrupt.csv")


def test_strict_known_lag_accepts_near_duplicate_when_bypass_is_not_smooth() -> None:
    thumbnails = np.full((10, 1, 1), 180, dtype=np.uint8)
    thumbnails[1, 0, 0] = 0
    thumbnails[7, 0, 0] = 100
    thumbnails[8, 0, 0] = 0
    thumbnails[9, 0, 0] = 200
    hashes = np.ones((10, 16), dtype=np.bool_)
    hashes[1] = False
    hashes[8] = False

    matches = _find_disruptive_returns(
        thumbnails,
        hashes,
        _adjacent_costs(thumbnails),
        AnalysisSettings(),
        emit_event=None,
        cancel_check=None,
    )

    match = next(item for item in matches if item.duplicate_index == 8)
    assert match.source_index == 1
    assert match.acceptance_mode == "strict-known-lag"
    assert match.bypass_jump >= 0.75 * min(match.left_jump, match.right_jump)


def test_strict_similarity_does_not_override_unknown_lag() -> None:
    thumbnails = np.full((10, 1, 1), 180, dtype=np.uint8)
    thumbnails[2, 0, 0] = 0
    thumbnails[7, 0, 0] = 100
    thumbnails[8, 0, 0] = 0
    thumbnails[9, 0, 0] = 200
    hashes = np.ones((10, 16), dtype=np.bool_)
    hashes[2] = False
    hashes[8] = False

    matches = _find_disruptive_returns(
        thumbnails,
        hashes,
        _adjacent_costs(thumbnails),
        AnalysisSettings(),
        emit_event=None,
        cancel_check=None,
    )

    assert all(item.duplicate_index != 8 for item in matches)
