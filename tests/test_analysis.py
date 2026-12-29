from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import shutil
from pathlib import Path

import pytest
import numpy as np
from PIL import ExifTags, Image

from frame_sorter import analysis, io_utils
from tests.conftest import content_hashes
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
    result = analyze_folder(frame_directory)
    previous_meta = result.metadata_path.read_bytes()
    write = analysis.atomic_write_text

    def publish_another_order(path: Path, text: str, **kwargs) -> None:
        write(path, text, **kwargs)
        context.setattr(analysis, "atomic_write_text", write)
        context.setattr(analysis, "_find_disruptive_returns", lambda *a, **kw: [])
        other = analyze_folder(frame_directory)
        assert other.csv_path.read_text(encoding="utf-8") != text

    with monkeypatch.context() as context:
        context.setattr(analysis, "atomic_write_text", publish_another_order)
        with pytest.raises(ValidationError, match="CSV изменился"):
            analyze_folder(frame_directory)
    preview_rename(frame_directory, result.csv_path)
    # Внешнее смешение частей также должно быть замечено обоими строгими входами.
    result.metadata_path.write_bytes(previous_meta)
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


def test_single_underscore_uses_default_names(tmp_path: Path) -> None:
    for name in ("_08.jpg", "_09.jpg"):
        Image.new("L", (16, 16)).save(tmp_path / name)
    result = analyze_folder(tmp_path)
    meta = json.loads(result.metadata_path.read_text(encoding="utf-8"))
    assert meta["target_names"] == ["frame_00000.jpg", "frame_00001.jpg"]


@pytest.mark.parametrize(("first", "expected"), [(0, []), (40, [1])])
def test_equal_candidates_keep_earliest_before_lag_check(
    tmp_path: Path, first: int, expected: list[int]
) -> None:
    for i, level in enumerate((first, 0, 80, 90, 110, 120, 140, 100, 0, 200)):
        Image.new("L", (64, 36), level).save(tmp_path / f"cam_{i}.jpg", quality=100)
    result = analyze_folder(tmp_path)
    meta = json.loads(result.metadata_path.read_text(encoding="utf-8"))
    assert [m["source_index"] for m in meta["matches"] if m["duplicate_index"] == 8] == expected


def test_settings_round_trip_preserves_plan(frame_directory: Path) -> None:
    result = analyze_folder(frame_directory)
    original = result.csv_path.read_bytes()
    settings = json.loads(result.metadata_path.read_text(encoding="utf-8"))["settings"]
    repeated = analyze_folder(frame_directory, settings=settings)
    assert repeated.plan_id == result.plan_id
    assert repeated.csv_path.read_bytes() == original
    assert settings["strict_return_lags"] == [7, 14]
    with pytest.raises(ValidationError, match="local-return-v3"):
        analyze_folder(frame_directory, settings={**settings, "strict_return_lags": [14, 7]})


@pytest.mark.parametrize("target", [
    ".frame-sort-state/transaction-test.csv",
    ".frame-sort-state/inner/plan.csv",
    "frame-sort-undo-0123456789abcdef0123456789abcdef.csv",
])
def test_reserved_output_rejected_before_writing(frame_directory: Path, target: str) -> None:
    path = frame_directory / target
    with pytest.raises(ValidationError, match="служебн|обратн"):
        analyze_folder(frame_directory, output_csv=path)
    assert not path.exists()
    assert not path.with_suffix(".meta.json").exists()
    assert not (frame_directory / ".frame-sort-state").exists()


@pytest.mark.parametrize("move", [False, True])
def test_analysis_preserves_undo_plan(frame_directory: Path, move: bool) -> None:
    plan = analyze_folder(frame_directory, output_csv=frame_directory / "frame-sort-undo-regular.csv")
    undo = apply_rename(frame_directory, plan.csv_path).undo_csv_path
    meta = undo.with_suffix(".meta.json")
    if move:
        undo = undo.rename(undo.with_name("restore.csv"))
        meta = meta.rename(undo.with_suffix(".meta.json"))
    pair = undo.read_bytes(), meta.read_bytes()
    with pytest.raises(ValidationError, match="обратн"):
        analyze_folder(frame_directory, output_csv=undo)
    assert undo.read_bytes() == pair[0]
    assert meta.read_bytes() == pair[1]
    preview_rename(frame_directory, undo)


def test_undo_appears_before_publication(frame_directory: Path) -> None:
    plan = analyze_folder(frame_directory)
    undo = apply_rename(frame_directory, plan.csv_path).undo_csv_path
    target = frame_directory / "new.csv"
    meta = target.with_suffix(".meta.json")
    pair = undo.read_bytes(), undo.with_suffix(".meta.json").read_bytes()

    def on_progress(event):
        if not target.exists():
            target.write_bytes(pair[0])
            meta.write_bytes(pair[1])

    with pytest.raises(ValidationError, match="обратн"):
        analyze_folder(frame_directory, target, emit_event=on_progress)
    assert target.read_bytes() == pair[0]
    assert meta.read_bytes() == pair[1]


@pytest.mark.parametrize("ext", [".jpg", ".JPEG"])
def test_analysis_rejects_disguised_png(tmp_path: Path, ext: str) -> None:
    path = tmp_path / ("image" + ext)
    Image.new("L", (32, 24)).save(path, format="PNG")
    before = path.read_bytes()
    with pytest.raises(ValidationError, match="image"):
        analyze_folder(tmp_path)
    assert list(tmp_path.iterdir()) == [path]
    assert path.read_bytes() == before


@pytest.mark.parametrize("operation", [preview_rename, apply_rename])
def test_preexisting_plan_for_png_rejected(tmp_path: Path, operation) -> None:
    path = tmp_path / "image.jpg"
    Image.new("L", (32, 24)).save(path)
    plan = analyze_folder(tmp_path)
    Image.new("L", (32, 24)).save(path, format="PNG")
    before = path.read_bytes()
    meta = json.loads(plan.metadata_path.read_text(encoding="utf-8"))
    meta["snapshot"][0].update(
        size=len(before), mtime_ns=path.stat().st_mtime_ns, sha256=hashlib.sha256(before).hexdigest()
    )
    meta["snapshot_sha256"] = analysis.snapshot_digest(meta["snapshot"])
    meta["plan_id"] = analysis.sort_plan_id(AnalysisSettings(), meta["snapshot_sha256"], [0], None)
    plan.metadata_path.write_text(json.dumps(meta), encoding="utf-8")
    with pytest.raises(ValidationError, match="image"):
        operation(tmp_path, plan.csv_path)
    assert path.read_bytes() == before
    assert not list((tmp_path / ".frame-sort-state").glob("transaction-*.json"))


@pytest.mark.parametrize("route", ["state_link", "alias", "destination"])
def test_logical_and_resolved_state_paths_are_protected(
    frame_directory: Path, tmp_path: Path, route: str
) -> None:
    state = frame_directory / ".frame-sort-state"
    external = tmp_path / "elsewhere"
    link, target = (external, state) if route == "alias" else (state, external)
    target.mkdir()
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows не разрешила создание ссылки.")
        raise
    parent = target if route == "destination" else link
    with pytest.raises(ValidationError, match="служебн"):
        analyze_folder(frame_directory, parent / "transaction-test.csv")
    assert not list(target.iterdir())
    assert link.is_symlink()


def test_invalid_exif_preserves_existing_plan(tmp_path: Path) -> None:
    path = tmp_path / "broken.jpg"
    Image.new("L", (8, 8), 100).save(path, "JPEG", exif=b"Exif\x00\x00II", dpi=(96, 96))
    (tmp_path / "frame-sort-plan.csv").write_text("old", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ValidationError, match="Не удалось декодировать broken.jpg"):
        analyze_folder(tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.parametrize("extra", [0, 1])
def test_expanded_index_respects_windows_name_limit(tmp_path: Path, extra: int) -> None:
    prefix = "🎞" * 124 + "a" * extra
    for digit in "0123456789١":
        Image.new("L", (8, 8)).save(tmp_path / f"{prefix}_{digit}.jpg")
    if extra:
        with pytest.raises(ValidationError, match="255"):
            analyze_folder(tmp_path)
        assert len(list(tmp_path.iterdir())) == 11
    else:
        plan = analyze_folder(tmp_path)
        preview_rename(tmp_path, plan.csv_path)
        assert json.loads(plan.metadata_path.read_text(encoding="utf-8"))["target_names"][-1] == (
            f"{prefix}_10.jpg"
        )


def _short_name(path: Path) -> Path:
    import ctypes

    if not hasattr(ctypes, "windll"):
        pytest.skip("Для проверки имён 8.3 нужна Windows.")
    buffer = ctypes.create_unicode_buffer(32768)
    size = ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, len(buffer))
    assert 0 < size < len(buffer)
    alias = path.with_name(Path(buffer.value).name)
    if alias == path:
        pytest.skip("Файловая система не создала короткое имя.")
    assert alias.samefile(path)
    return alias


@pytest.mark.parametrize("variant", ["reserved", "moved", "without_metadata"])
def test_short_name_cannot_overwrite_undo(frame_directory: Path, variant: str) -> None:
    plan = analyze_folder(frame_directory)
    undo = apply_rename(frame_directory, plan.csv_path).undo_csv_path
    meta = undo.with_suffix(".meta.json")
    if variant == "moved":
        undo = undo.rename(undo.with_name("restore-long-name.csv"))
        meta = meta.rename(undo.with_suffix(".meta.json"))
    if variant == "without_metadata":
        meta.unlink()
    alias = _short_name(undo)
    before = {p.name: p.read_bytes() for p in frame_directory.iterdir() if p.is_file()}
    with pytest.raises(ValidationError, match="обратн"):
        analyze_folder(frame_directory, alias)
    assert {p.name: p.read_bytes() for p in frame_directory.iterdir() if p.is_file()} == before
    assert not alias.with_suffix(".meta.json").exists()
    if meta.exists():
        preview_rename(frame_directory, undo)


def test_short_name_of_regular_plan_is_writable(frame_directory: Path) -> None:
    path = frame_directory / "frame-sort-undo-regular.csv"
    path.write_text("старый план", encoding="utf-8")
    plan = analyze_folder(frame_directory, _short_name(path))
    assert plan.csv_path == path
    preview_rename(frame_directory, path)


def test_short_name_becomes_reserved_during_analysis(frame_directory: Path) -> None:
    target = frame_directory / ("frame-sort-undo-" + "1" * 32 + ".csv")
    target.write_bytes(b"reserved")
    alias = _short_name(target)
    target.unlink()

    def occupy_alias(event):
        if not target.exists():
            target.write_bytes(b"reserved")
            assert alias.samefile(target)

    with pytest.raises(ValidationError, match="обратн"):
        analyze_folder(frame_directory, alias, emit_event=occupy_alias)
    assert target.read_bytes() == b"reserved"
    assert not alias.with_suffix(".meta.json").exists()


@pytest.mark.parametrize("change", ["link", "replacement", "rewrite", "addition", "transaction", "case"])
def test_analysis_preserves_previous_plan_on_changed_input(
    frame_directory: Path, tmp_path: Path, change: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from frame_sorter.exceptions import TransactionError

    if change == "case":
        min(frame_directory.glob("*.jpg")).rename(frame_directory / "im0.jpg")
    original = analyze_folder(frame_directory)
    previous = {p: p.read_bytes() for p in (original.csv_path, original.metadata_path)}
    frame = min(frame_directory.glob("*.jpg"))
    external = tmp_path / "external.jpg"
    external.write_bytes(frame.read_bytes())
    old_bytes = external.read_bytes()
    saved = tmp_path / "saved.jpg"
    extra = frame_directory / "extra.jpg"
    journal = frame_directory / ".frame-sort-state" / "transaction-new.json"

    def watch_reads(path: Path) -> bytes:
        assert not path.is_symlink(), "Анализ обратился к цели ссылки"
        return read_bytes(path)

    def change_input(event: dict) -> None:
        if event["phase"] != "loading":
            return
        if event["processed"]:
            if change == "addition":
                extra.write_bytes(old_bytes)
            if change == "transaction":
                journal.parent.mkdir()
                journal.write_text('{"status":"prepared"}', encoding="utf-8")
        elif change == "case":
            frame.rename(frame.with_name("IM0.jpg"))
        elif change == "rewrite":
            frame.write_bytes(old_bytes + b"changed")
        elif change in {"link", "replacement"}:
            frame.rename(saved)
            if change == "link":
                frame.symlink_to(external)
            else:
                from shutil import copy2

                copy2(saved, frame)
                assert frame.stat().st_mtime_ns == saved.stat().st_mtime_ns

    read_bytes = Path.read_bytes
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", watch_reads)
        with pytest.raises(TransactionError if change == "transaction" else ValidationError):
            analyze_folder(frame_directory, emit_event=change_input)
    assert {p: p.read_bytes() for p in previous} == previous
    assert external.read_bytes() == old_bytes
    journal.unlink(missing_ok=True)
    if frame.is_symlink():
        frame.unlink()
        saved.rename(frame)
    current = analyze_folder(frame_directory)
    assert preview_rename(frame_directory, current.csv_path).plan_id == current.plan_id


@pytest.mark.parametrize("alias", [False, True])
def test_swap_at_end_of_scan_rejected_before_decode(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, alias: bool,
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder)
    paths = (plan.csv_path, plan.metadata_path)
    original = [path.read_bytes() for path in paths]
    frame = min(folder.glob("*.jpg"))
    saved = folder.parent / "saved.jpg"
    collect = io_utils._collect_frame_paths

    def swap(root):
        entries = collect(root)
        frame.rename(saved)
        if alias:
            frame.symlink_to(saved)
        else:
            shutil.copy2(saved, frame)
        return entries

    with monkeypatch.context() as context:
        context.setattr(io_utils, "_collect_frame_paths", swap)
        context.setattr(analysis, "_load_features", lambda *a, **kw: pytest.fail("Начато чтение"))
        with pytest.raises(ValidationError, match="JPEG"):
            analyze_folder(folder)
    assert [path.read_bytes() for path in paths] == original
    frame.unlink()
    saved.rename(frame)
    assert analyze_folder(folder).plan_id == plan.plan_id


@pytest.mark.parametrize("part", ["csv", "metadata"])
@pytest.mark.parametrize("existing", [False, True])
def test_moved_undo_survives_late_plan_publication(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, part: str, existing: bool,
) -> None:
    folder = frame_directory
    original = content_hashes(folder)
    plan = analyze_folder(folder)
    undo = apply_rename(folder, plan.csv_path).undo_csv_path
    target = plan.csv_path if existing else folder / "restore.csv"
    metadata = io_utils.metadata_path_for
    before = (undo.read_bytes(), metadata(undo).read_bytes())
    write = io_utils._write_text

    def move(descriptor, text):
        write(descriptor, text)
        if (part == "csv") == text.startswith("position,") and undo.exists():
            undo.replace(target)
            metadata(undo).replace(metadata(target))

    with monkeypatch.context() as context:
        context.setattr(io_utils, "_write_text", move)
        with pytest.raises(ValidationError, match="обратн"):
            analyze_folder(folder, output_csv=target)
    assert target.read_bytes() == before[0]
    assert metadata(target).read_bytes() == before[1]
    assert not list(folder.glob(".*.tmp"))
    preview_rename(folder, target)
    apply_rename(folder, target)
    assert content_hashes(folder) == original


@pytest.mark.skipif(io_utils.os.name != "nt", reason="Защита записей Windows")
@pytest.mark.parametrize("existing", [False, True])
def test_both_plan_replacements_hold_neighbor_until_commit(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, existing: bool,
) -> None:
    folder = frame_directory
    result = analyze_folder(folder)
    csv_path = result.csv_path
    metadata = result.metadata_path
    if not existing:
        csv_path.unlink()
        metadata.unlink()
    peer = {csv_path: metadata, metadata: csv_path}
    incoming = folder / "outside"
    incoming.write_bytes(b"independent")
    attempts = []
    install = io_utils.install_prepared

    def try_move(fd, source, target, *, replace):
        assert replace is (target == csv_path and existing)
        if target in peer:
            with pytest.raises(PermissionError):
                io_utils.os.replace(incoming, peer[target])
            attempts.append(target)
        install(fd, source, target, replace=replace)

    with monkeypatch.context() as context:
        context.setattr(io_utils, "install_prepared", try_move)
        analyze_folder(folder)
    assert attempts == [csv_path, metadata]
    assert incoming.read_bytes() == b"independent"
    assert preview_rename(folder, csv_path).plan_id == result.plan_id


@pytest.mark.parametrize("addition", [False, True])
def test_last_scan_detects_an_earlier_change(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, addition: bool
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder)
    paths = (plan.csv_path, plan.metadata_path)
    before = [path.read_bytes() for path in paths]
    frames = sorted(folder.glob("*.jpg"))
    shutil.copyfile(frames[-1], frames[8])
    collect, entry = io_utils._collect_frame_paths, io_utils._frame_entry
    seen = []

    def check(index, path):
        seen.append(path)
        if len(seen) == len(frames):
            first = seen[0]
            if addition:
                shutil.copyfile(first, folder / "VID_20260813_120000_00012.jpg")
            else:
                info = first.stat()
                io_utils.os.utime(first, ns=(info.st_atime_ns, info.st_mtime_ns + 100_000_000))
        return entry(index, path)

    def last_scan(root):
        with monkeypatch.context() as scan:
            scan.setattr(io_utils, "_frame_entry", check)
            return collect(root)

    with monkeypatch.context() as context:
        validate = analysis.validate_frames_directory

        def start_validation(root):
            result = validate(root)
            context.setattr(io_utils, "_collect_frame_paths", last_scan)
            return result

        context.setattr(analysis, "validate_frames_directory", start_validation)
        with pytest.raises(ValidationError, match="изменил"):
            analyze_folder(folder)
    assert len(seen) >= len(frames)
    assert [path.read_bytes() for path in paths] == before
    retry = analyze_folder(folder)
    assert preview_rename(folder, retry.csv_path).plan_id == retry.plan_id


@pytest.mark.parametrize("same_bytes", [False, True])
def test_separate_undo_moves_cannot_lose_the_metadata(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, same_bytes: bool
) -> None:
    folder = frame_directory
    plan = analyze_folder(folder)
    if same_bytes:
        apply_rename(folder, plan.csv_path)
        plan = analyze_folder(folder)
        assert preview_rename(folder, plan.csv_path).rename_count == 0
    original = content_hashes(folder)
    undo = apply_rename(folder, plan.csv_path).undo_csv_path
    meta = io_utils.metadata_path_for(undo)
    target, target_meta = plan.csv_path, plan.metadata_path
    expected_csv, expected_meta = undo.read_bytes(), meta.read_bytes()
    write, replace = io_utils._write_text, io_utils.os.replace

    def move_csv(descriptor, text):
        write(descriptor, text)
        if text.startswith("{"):
            assert (target.read_bytes() == expected_csv) == same_bytes
            replace(undo, target)

    install = io_utils.install_prepared

    def finish_move(fd, source, dest, **options):
        if dest == target_meta:
            replace(meta, dest)
        install(fd, source, dest, **options)

    with monkeypatch.context() as context:
        context.setattr(io_utils, "_write_text", move_csv)
        context.setattr(io_utils, "install_prepared", finish_move)
        with pytest.raises(ValidationError):
            analyze_folder(folder)
    assert not undo.exists()
    if meta.exists():
        meta.replace(target_meta)
    assert target.read_bytes() == expected_csv
    assert target_meta.read_bytes() == expected_meta
    assert not list(folder.glob(".*.tmp"))
    preview_rename(folder, target)
    apply_rename(folder, target)
    assert content_hashes(folder) == original


@pytest.mark.skipif(io_utils.os.name != "nt", reason="Перенос подготовленного плана Windows")
@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("part", ["csv_path", "metadata_path"])
def test_publish_same_open_object(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, existing: bool, part: str,
) -> None:
    folder = frame_directory
    other = folder.parent / f"{folder.name}-other"
    shutil.copytree(folder, other)
    peer = analyze_folder(other)
    plan = analyze_folder(folder)
    target, foreign = getattr(plan, part), getattr(peer, part)
    assert peer.csv_path.read_bytes() == plan.csv_path.read_bytes()
    if part == "csv_path":
        foreign.write_bytes(b"foreign")
    expected = foreign.read_bytes()
    if not existing:
        plan.csv_path.unlink()
        plan.metadata_path.unlink()
    install = io_utils.install_prepared
    attempts = []

    def substitute(fd, source, dest, *, replace):
        if dest == target:
            attempts.append(source)
            try:
                source.rename(source.with_suffix(".aside"))
                foreign.rename(source)
            except PermissionError:
                pass
            except FileNotFoundError:
                # Подготовленная в файловой транзакции запись пока не видна снаружи.
                assert part == "metadata_path" and existing
                with pytest.raises(OSError):
                    foreign.rename(source)
        install(fd, source, dest, replace=replace)

    with monkeypatch.context() as patch:
        patch.setattr(io_utils, "install_prepared", substitute)
        result = analyze_folder(folder)
    assert len(attempts) == 1
    assert target.read_bytes() != expected
    assert foreign.read_bytes() == expected
    assert preview_rename(folder, result.csv_path).plan_id == plan.plan_id
    repeated = analyze_folder(folder)
    preview_rename(folder, repeated.csv_path)
    apply_rename(folder, repeated.csv_path)


@pytest.mark.skipif(io_utils.os.name != "nt", reason="Перенос метаданных Windows")
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("offset", [0, 8])
def test_undo_arriving_as_metadata_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool, offset: int,
) -> None:
    folder = tmp_path / "frames"
    folder.mkdir()
    for i in range(3):
        Image.new("RGB", (32, 32), (12, 34 + 33 * i, 56)).save(folder / f"cam_{i + offset:02d}.jpg")
    original = content_hashes(folder)
    undo = apply_rename(folder, analyze_folder(folder).csv_path).undo_csv_path
    assert (content_hashes(folder) == original) == (offset == 0)
    plan = analyze_folder(folder)
    csv_path, target = plan.csv_path, plan.metadata_path
    assert csv_path.read_bytes() == undo.read_bytes()
    undo.unlink()
    if not existing:
        target.unlink()
    incoming = io_utils.metadata_path_for(undo)
    expected = incoming.read_bytes()
    install = io_utils.install_prepared
    verified = []

    reserve = analysis._reserve_metadata

    def move_metadata():
        incoming.replace(target)
        verified.append(preview_rename(folder, csv_path))

    def before_reservation(transaction, path):
        move_metadata()
        reserve(transaction, path)

    def insert_undo(descriptor, temporary, path, *, replace):
        if path == target and not existing:
            move_metadata()
        install(descriptor, temporary, path, replace=replace)

    with monkeypatch.context() as patch:
        patch.setattr(analysis, "_reserve_metadata", before_reservation)
        patch.setattr(io_utils, "install_prepared", insert_undo)
        with pytest.raises(ValidationError):
            analyze_folder(folder)

    assert verified == [preview_rename(folder, csv_path)]
    assert target.read_bytes() == expected
    assert not list(folder.glob(".*.tmp*"))
    apply_rename(folder, csv_path)
    assert content_hashes(folder) == original
    target.rename(folder / "saved.json")
    retry = analyze_folder(folder)
    assert preview_rename(folder, csv_path).plan_id == retry.plan_id


@pytest.mark.skipif(io_utils.os.name != "nt", reason="Перенос метаданных Windows")
def test_failed_metadata_transfer_keeps_previous_plan(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = analyze_folder(frame_directory)
    before = plan.metadata_path.read_bytes()
    install = io_utils.install_prepared

    def fail_metadata(descriptor, temporary, path, *, replace):
        if path == plan.metadata_path:
            raise OSError("Ошибка переноса метаданных")
        install(descriptor, temporary, path, replace=replace)

    with monkeypatch.context() as patch:
        patch.setattr(io_utils, "install_prepared", fail_metadata)
        with pytest.raises(ValidationError):
            analyze_folder(frame_directory)
    assert plan.metadata_path.read_bytes() == before
    assert not list(frame_directory.glob(".*.tmp*"))
    assert preview_rename(frame_directory, plan.csv_path).plan_id == plan.plan_id


@pytest.mark.skipif(io_utils.os.name != "nt", reason="Резервирование имени в NTFS")
@pytest.mark.parametrize("abort", [True, False])
def test_metadata_cannot_be_replaced_until_commit(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, abort: bool,
) -> None:
    plan = analyze_folder(frame_directory)
    previous = plan.metadata_path.read_bytes()
    incoming = frame_directory / "incoming.json"
    incoming.write_bytes(b'{"algorithm_version":"undo-v1"}')
    confirm = analysis.FileTransaction.commit
    blocked = []

    def compete(transaction):
        assert plan.metadata_path.exists()
        with pytest.raises(OSError):
            incoming.replace(plan.metadata_path)
        blocked.append(True)
        if abort:
            raise OSError("Прервано перед подтверждением")
        confirm(transaction)

    with monkeypatch.context() as patch:
        patch.setattr(analysis.FileTransaction, "commit", compete)
        if abort:
            with pytest.raises(ValidationError):
                analyze_folder(frame_directory)
        else:
            analyze_folder(frame_directory)
    assert blocked == [True]
    assert incoming.read_bytes() == b'{"algorithm_version":"undo-v1"}'
    assert plan.metadata_path.read_bytes() == previous
    assert preview_rename(frame_directory, plan.csv_path).plan_id == plan.plan_id


@pytest.mark.skipif(os.name != "nt", reason="Уведомления каталога Windows")
@pytest.mark.parametrize("api", ["cli", "web"])
@pytest.mark.parametrize("change", ["time", "name", "reverted_time"])
def test_jpeg_update_during_history_poll(
    frame_directory: Path, monkeypatch: pytest.MonkeyPatch, api: str, change: str,
) -> None:
    import logging
    from contextlib import contextmanager

    from frame_sorter import cli
    from tests.test_web_app import _web_action

    folder = frame_directory
    apply_rename(folder, analyze_folder(folder).csv_path)
    plan = analyze_folder(folder)
    frame = min(folder.glob("*.jpg"))
    watch = io_utils.watch_directory
    changes = []

    def artifacts():
        return [(p.stat().st_ino, p.read_bytes()) for p in (plan.csv_path, plan.metadata_path)]

    def run():
        if api == "web":
            return _web_action(folder, "analyze")
        return cli.main(["analyze", "--folder", str(folder)])

    @contextmanager
    def observe(path, **options):
        with watch(path, **options) as poll:
            def check():
                if path == folder / io_utils.STATE_DIRECTORY_NAME and not changes:
                    changes.append(frame)
                    if change == "name":
                        shutil.copyfile(frame, folder / "new_00099.jpg")
                    else:
                        stamp = frame.stat().st_mtime_ns
                        os.utime(frame, ns=(stamp, stamp + 1_000_000_000))
                        if change == "reverted_time":
                            os.utime(frame, ns=(stamp, stamp))
                return poll()
            yield check

    before = artifacts()
    monkeypatch.setattr(cli, "setup_logging", lambda: logging.getLogger(__name__))
    with monkeypatch.context() as patch:
        patch.setattr(io_utils, "watch_directory", observe)
        assert run() == ("failed" if api == "web" else 1)
    assert changes == [frame]
    assert artifacts() == before
    assert run() == ("completed" if api == "web" else 0)
    preview_rename(folder, plan.csv_path)
