from __future__ import annotations

import ast
import importlib.util
import os
import struct
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).parents[2]
DEMO_GIF = ROOT / "docs" / "assets" / "crash-recovery-demo.gif"
DEMO_SCRIPT = ROOT / "scripts" / "demo" / "record_crash_recovery_demo.py"

MAX_GIF_WIDTH = 720
MAX_GIF_FRAMES = 60
MAX_GIF_BYTES = 2 * 1024 * 1024
_SKIPPED_DIRS = frozenset({".git", ".venv", "node_modules"})


@dataclass(frozen=True, slots=True)
class ParsedGif:
    header: bytes
    width: int
    height: int
    frame_count: int
    size_bytes: int


def parse_gif_bytes(data: bytes) -> ParsedGif:
    """Pure-Python GIF87a/GIF89a parser returning header, dimensions, and frame count."""
    size_bytes = len(data)
    if size_bytes < 13:
        raise ValueError("GIF data is truncated (fewer than 13 bytes)")
    header = data[:6]
    if header not in (b"GIF89a", b"GIF87a"):
        raise ValueError(f"unsupported GIF header: {header!r}")

    width, height, packed = struct.unpack_from("<HHB", data, 6)
    pos = 13
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))

    frame_count = 0
    while pos < size_bytes:
        introducer = data[pos]
        pos += 1
        if introducer == 0x3B:  # Trailer
            break
        if introducer == 0x21:  # Extension block
            if pos >= size_bytes:
                raise ValueError("truncated GIF extension")
            pos += 1  # extension label
            while pos < size_bytes:
                sub_len = data[pos]
                pos += 1
                if sub_len == 0:
                    break
                pos += sub_len
        elif introducer == 0x2C:  # Image descriptor
            if pos + 9 > size_bytes:
                raise ValueError("truncated GIF image descriptor")
            img_packed = data[pos + 8]
            pos += 9
            if img_packed & 0x80:
                pos += 3 * (1 << ((img_packed & 0x07) + 1))
            if pos >= size_bytes:
                raise ValueError("truncated GIF LZW minimum code size")
            pos += 1  # LZW minimum code size
            while pos < size_bytes:
                sub_len = data[pos]
                pos += 1
                if sub_len == 0:
                    break
                pos += sub_len
            frame_count += 1
        else:
            raise ValueError(f"unexpected GIF block introducer 0x{introducer:02x}")

    return ParsedGif(
        header=header,
        width=width,
        height=height,
        frame_count=frame_count,
        size_bytes=size_bytes,
    )


def _load_demo_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "polaris_record_crash_recovery_demo", DEMO_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _find_mp4_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in _SKIPPED_DIRS]
        for filename in filenames:
            if filename.lower().endswith(".mp4"):
                found.append(Path(dirpath) / filename)
    return sorted(found)


def test_crash_recovery_demo_gif_meets_strict_media_guards() -> None:
    assert DEMO_GIF.is_file(), f"missing demo GIF at {DEMO_GIF}"
    raw = DEMO_GIF.read_bytes()
    parsed = parse_gif_bytes(raw)

    assert parsed.header in (b"GIF89a", b"GIF87a")
    assert 1 <= parsed.width <= MAX_GIF_WIDTH
    assert parsed.height > 0
    assert 1 <= parsed.frame_count <= MAX_GIF_FRAMES
    assert 0 < parsed.size_bytes <= MAX_GIF_BYTES


def test_repository_contains_zero_mp4_files() -> None:
    assert _find_mp4_files(ROOT) == []


def test_record_crash_recovery_demo_script_syntax_and_help() -> None:
    assert DEMO_SCRIPT.is_file()
    source = DEMO_SCRIPT.read_text(encoding="utf-8")
    ast.parse(source, filename=str(DEMO_SCRIPT))

    completed = subprocess.run(
        [sys.executable, str(DEMO_SCRIPT), "--help"],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert completed.returncode == 0, completed.stderr
    assert "--output" in completed.stdout
    assert "--verify-only" in completed.stdout


def test_demo_scene_and_gif_metadata_helpers(tmp_path: Path) -> None:
    module: Any = _load_demo_module()
    sample = module.DrillResult(
        model="llama3.2",
        daemon_pid_before=41001,
        daemon_pid_after=41099,
        kill_returncode=-9,
        run_id="run_0123456789abcdef0123456789abcdef",
        lease_expires_at="2026-12-01T14:00:30.000000Z",
        lease_wait_seconds=30.6,
        approval_id="approval_fedcba9876543210fedcba9876543210",
        approval_kind="tool_execution",
        approval_tool="write_file",
        read_file_step_count=1,
        read_file_attempts=1,
        http_fetch_step_count=1,
        http_fetch_attempts=2,
        write_file_step_count=1,
        write_file_attempts=1,
        report_existed_before_approval=False,
        report_existed_after_approval=True,
        report_size_bytes=165,
        report_sha256="a" * 64,
        write_receipt_recorded=True,
        lease_expired_event_recorded=True,
        replay_event_count=62,
        replay_total_tokens=812,
        replay_actual_models=("llama3.2",),
        replay_final_output="Inventory reused and report.md written.",
        replay_provider_calls_delta=0,
        replay_tool_steps_delta=0,
    )

    scenes = module.build_demo_scenes(sample)
    assert len(scenes) == 6
    frames = module.expand_frame_specs(scenes, fps=2)
    assert module.MIN_FRAMES <= len(frames) <= module.MAX_FRAMES
    assert frames[0].frame_index == 0
    assert frames[-1].frame_index == len(frames) - 1
    assert frames[-1].elapsed_seconds == pytest.approx(len(frames) / 2.0)

    rendered_text = "\n".join(line.text for scene in scenes for line in scene.lines)
    assert "kill -9 41001" in rendered_text
    assert sample.run_id in rendered_text
    assert sample.approval_id in rendered_text
    assert f"polaris approve {sample.approval_id}" in rendered_text
    assert f"/approve {sample.approval_id}" in rendered_text
    assert "provider re-calls = 0" in rendered_text

    # Cross-check script's GIF parser on the real artifact and a synthetic 2-frame GIF.
    real_meta = module.parse_gif_metadata(DEMO_GIF)
    assert real_meta.width <= MAX_GIF_WIDTH
    assert 1 <= real_meta.frame_count <= MAX_GIF_FRAMES

    image_block = (
        b"\x2c"
        + struct.pack("<HHHHB", 0, 0, 1, 1, 0)
        + b"\x02"  # LZW minimum code size
        + b"\x02\x44\x01"  # 1 sub-block
        + b"\x00"  # block terminator
    )
    two_frame_gif = (
        b"GIF89a"
        + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0)
        + (b"\x00\x00\x00" * 2)  # 2-color Global Color Table
        + image_block
        + image_block
        + b"\x3b"
    )
    synthetic_path = tmp_path / "two-frame.gif"
    synthetic_path.write_bytes(two_frame_gif)
    parsed_synthetic = module.parse_gif_metadata(synthetic_path)
    assert parsed_synthetic.header == b"GIF89a"
    assert parsed_synthetic.width == 1
    assert parsed_synthetic.height == 1
    assert parsed_synthetic.frame_count == 2

    invalid_path = tmp_path / "bad.gif"
    invalid_path.write_bytes(b"NOTAGIF000000000")
    with pytest.raises(ValueError, match="invalid GIF header"):
        module.parse_gif_metadata(invalid_path)
