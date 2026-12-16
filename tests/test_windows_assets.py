"""Unit tests for Windows PyInstaller build requirements, offline icon generator, and frozen entrypoints."""

from __future__ import annotations

import ast
import importlib.util
import multiprocessing
import re
import runpy
import struct
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from PIL import Image

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
WINDOWS_PACKAGING_DIR: Path = REPO_ROOT / "packaging" / "windows"
REQUIREMENTS_BUILD_PATH: Path = WINDOWS_PACKAGING_DIR / "requirements-build.txt"
GENERATE_ICON_PATH: Path = WINDOWS_PACKAGING_DIR / "generate_icon.py"
ENTRY_GUI_PATH: Path = WINDOWS_PACKAGING_DIR / "entry_gui.py"
ENTRY_CLI_PATH: Path = WINDOWS_PACKAGING_DIR / "entry_cli.py"
PYPROJECT_PATH: Path = REPO_ROOT / "pyproject.toml"

EXPECTED_ICON_SIZES: tuple[tuple[int, int], ...] = (
    (16, 16),
    (24, 24),
    (32, 32),
    (48, 48),
    (64, 64),
    (128, 128),
    (256, 256),
)

_PINNED_REQ_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*==[A-Za-z0-9][A-Za-z0-9._+-]*$")


def _load_module_from_path(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _parse_ico_directory_sizes(data: bytes) -> list[tuple[int, int]]:
    assert len(data) >= 6, "ICO payload is shorter than the 6-byte ICONDIR header"
    reserved, img_type, count = struct.unpack("<HHH", data[:6])
    assert reserved == 0, f"ICO reserved header field must be 0 (got {reserved})"
    assert img_type == 1, f"ICO resource type must be 1 for icon (got {img_type})"
    assert len(data) >= 6 + count * 16, "ICO payload truncated inside ICONDIRENTRY table"

    sizes: list[tuple[int, int]] = []
    for idx in range(count):
        offset = 6 + idx * 16
        width_byte, height_byte = struct.unpack("<BB", data[offset : offset + 2])
        width = 256 if width_byte == 0 else width_byte
        height = 256 if height_byte == 0 else height_byte
        sizes.append((width, height))
    return sizes


def _is_main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False
    left, right = test.left, test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(right, ast.Constant)
        and right.value == "__main__"
    ) or (
        isinstance(right, ast.Name)
        and right.id == "__name__"
        and isinstance(left, ast.Constant)
        and left.value == "__main__"
    )


def _is_freeze_support_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "freeze_support":
        return isinstance(func.value, ast.Name) and func.value.id == "multiprocessing"
    return isinstance(func, ast.Name) and func.id == "freeze_support"


# ---------------------------------------------------------------------------
# Build requirements (packaging/windows/requirements-build.txt)
# ---------------------------------------------------------------------------


def test_requirements_build_pins_pyinstaller_without_touching_pyproject() -> None:
    assert REQUIREMENTS_BUILD_PATH.is_file()
    raw_lines = REQUIREMENTS_BUILD_PATH.read_text(encoding="utf-8").splitlines()
    req_lines = [
        line.split("#", 1)[0].strip()
        for line in raw_lines
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert req_lines, "requirements-build.txt must declare at least one pinned build requirement"

    pyinstaller_lines = []
    for req in req_lines:
        assert "http://" not in req and "https://" not in req and "git+" not in req
        assert _PINNED_REQ_RE.match(req), f"Build requirement must use exact '==' pin: {req!r}"
        pkg_name = req.split("==", 1)[0].lower()
        if pkg_name == "pyinstaller":
            pyinstaller_lines.append(req)

    assert len(pyinstaller_lines) == 1, f"Expected one pinned pyinstaller line, got {pyinstaller_lines!r}"

    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    project = pyproject["project"]
    all_pyproject_deps = list(project.get("dependencies", []))
    for extras in project.get("optional-dependencies", {}).values():
        all_pyproject_deps.extend(extras)
    assert all("pyinstaller" not in dep.lower() for dep in all_pyproject_deps)


# ---------------------------------------------------------------------------
# Offline Pillow icon generator (packaging/windows/generate_icon.py)
# ---------------------------------------------------------------------------


def test_generate_icon_script_is_valid_ast_and_100_percent_offline() -> None:
    source = GENERATE_ICON_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(GENERATE_ICON_PATH))

    assert "http://" not in source.lower()
    assert "https://" not in source.lower()

    forbidden_modules = {"urllib", "http", "requests", "httpx", "socket", "ftplib", "ssl"}
    imported_roots: set[str] = set()
    imported_symbols: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported_roots.add(node.module.split(".", 1)[0])
            for alias in node.names:
                imported_symbols.add(alias.name)

    assert not (imported_roots & forbidden_modules), (
        f"generate_icon.py must not import network modules: {imported_roots & forbidden_modules}"
    )
    assert "ImageFont" not in imported_symbols, "generate_icon.py must not depend on external system fonts"


def test_render_icon_image_has_recognizable_multi_color_emblem() -> None:
    module = _load_module_from_path("_test_generate_icon_render", GENERATE_ICON_PATH)
    try:
        assert tuple(module.ICON_SIZES) == EXPECTED_ICON_SIZES

        img = module.render_icon_image(256)
        assert img.mode == "RGBA"
        assert img.size == (256, 256)

        # Corners remain transparent so the icon silhouette sits cleanly on any taskbar theme.
        assert img.getpixel((0, 0))[3] == 0
        assert img.getpixel((255, 0))[3] == 0

        # Interior contains opaque navy document pixels, emerald badge pixels, and white accents.
        pixels = list(img.getdata())
        opaque_pixels = [px for px in pixels if px[3] > 200]
        assert len(opaque_pixels) > 256 * 256 * 0.40

        has_navy = any(r < 50 and g < 85 and b > 60 for r, g, b, _ in opaque_pixels)
        has_emerald = any(g > 150 and g > r + 80 and b > 80 for r, g, b, _ in opaque_pixels)
        has_white = any(r > 240 and g > 240 and b > 240 for r, g, b, _ in opaque_pixels)
        assert has_navy, "Expected deep navy document tones in rendered emblem"
        assert has_emerald, "Expected emerald verification badge tones in rendered emblem"
        assert has_white, "Expected white checkmark/halo accents in rendered emblem"
    finally:
        sys.modules.pop("_test_generate_icon_render", None)


def test_generate_icon_writes_multi_resolution_ico_in_tmp_path(tmp_path: Path) -> None:
    module = _load_module_from_path("_test_generate_icon_ico", GENERATE_ICON_PATH)
    try:
        out_ico = tmp_path / "nested" / "double_check_pdf.ico"
        written = module.generate_icon(out_ico)

        assert written == out_ico
        assert out_ico.is_file()
        raw = out_ico.read_bytes()
        assert len(raw) > 1024

        header_sizes = _parse_ico_directory_sizes(raw)
        assert sorted(header_sizes) == list(EXPECTED_ICON_SIZES)

        with Image.open(out_ico) as ico:
            assert ico.format == "ICO"
            assert ico.size == (256, 256)
            assert set(ico.info["sizes"]) == set(EXPECTED_ICON_SIZES)

            for dim in EXPECTED_ICON_SIZES:
                frame = ico.ico.getimage(dim)
                assert frame.size == dim
                assert frame.mode == "RGBA"
                alpha_bbox = frame.getchannel("A").getbbox()
                assert alpha_bbox is not None, f"Frame {dim} has no visible pixels"
    finally:
        sys.modules.pop("_test_generate_icon_ico", None)


def test_generate_icon_validates_sizes(tmp_path: Path) -> None:
    module = _load_module_from_path("_test_generate_icon_validate", GENERATE_ICON_PATH)
    try:
        with pytest.raises(ValueError):
            module.generate_icon(tmp_path / "bad_empty.ico", sizes=[])
        with pytest.raises(ValueError):
            module.generate_icon(tmp_path / "bad_large.ico", sizes=[(512, 512)])
        with pytest.raises(ValueError):
            module.generate_icon(tmp_path / "bad_zero.ico", sizes=[(0, 16)])
        with pytest.raises(ValueError):
            module.render_icon_image(0)
    finally:
        sys.modules.pop("_test_generate_icon_validate", None)


def test_generate_icon_cli_subprocess_writes_only_requested_output(tmp_path: Path) -> None:
    default_repo_ico = REPO_ROOT / "build" / "windows" / "double_check_pdf.ico"
    existed_before = default_repo_ico.exists()

    out_ico = tmp_path / "cli_out" / "app.ico"
    proc = subprocess.run(
        [sys.executable, str(GENERATE_ICON_PATH), "--output", str(out_ico)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"generate_icon.py failed: {proc.stderr}"
    assert out_ico.is_file()
    assert sorted(_parse_ico_directory_sizes(out_ico.read_bytes())) == list(EXPECTED_ICON_SIZES)
    assert default_repo_ico.exists() == existed_before


# ---------------------------------------------------------------------------
# Frozen wrapper entrypoints (entry_gui.py & entry_cli.py)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("script_path", "expected_module"),
    [
        (ENTRY_GUI_PATH, "pdf_checker.launcher"),
        (ENTRY_CLI_PATH, "pdf_checker.cli"),
    ],
)
def test_entry_wrapper_ast_calls_freeze_support_before_app_import_and_main(
    script_path: Path,
    expected_module: str,
) -> None:
    assert script_path.is_file()
    source = script_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(script_path))

    # Top-level statements must NOT import pdf_checker before freeze_support() runs.
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                assert not alias.name.startswith("pdf_checker"), (
                    f"{script_path.name} must not import {alias.name} at module top level"
                )
        elif isinstance(stmt, ast.ImportFrom):
            assert not (stmt.module or "").startswith("pdf_checker"), (
                f"{script_path.name} must not import from {stmt.module} at module top level"
            )

    main_guards = [stmt for stmt in tree.body if _is_main_guard(stmt)]
    assert len(main_guards) == 1, f"{script_path.name} must define a single __main__ guard"
    guard_body = main_guards[0].body

    freeze_idx: int | None = None
    import_idx: int | None = None
    call_idx: int | None = None
    freeze_line: int | None = None
    import_line: int | None = None
    call_line: int | None = None
    imported_main_alias: str | None = None

    for idx, stmt in enumerate(guard_body):
        if isinstance(stmt, ast.Expr) and _is_freeze_support_call(stmt.value) and freeze_idx is None:
            freeze_idx = idx
            freeze_line = stmt.lineno

        if (
            isinstance(stmt, ast.ImportFrom)
            and stmt.module == expected_module
            and any(alias.name == "main" for alias in stmt.names)
        ):
            import_idx = idx
            import_line = stmt.lineno
            for alias in stmt.names:
                if alias.name == "main":
                    imported_main_alias = alias.asname or alias.name

        for subnode in ast.walk(stmt):
            if (
                isinstance(subnode, ast.Call)
                and isinstance(subnode.func, ast.Name)
                and subnode.func.id == (imported_main_alias or "main")
                and call_idx is None
            ):
                call_idx = idx
                call_line = subnode.lineno

    assert freeze_idx is not None, f"{script_path.name} must call multiprocessing.freeze_support()"
    assert import_idx is not None, f"{script_path.name} must import main from {expected_module}"
    assert call_idx is not None, f"{script_path.name} must invoke {expected_module}.main()"
    assert freeze_idx < import_idx < call_idx
    assert freeze_line is not None and import_line is not None and call_line is not None
    assert freeze_line < import_line < call_line


@pytest.mark.parametrize(
    ("script_path", "target_module", "exit_code"),
    [
        (ENTRY_GUI_PATH, "pdf_checker.launcher", 0),
        (ENTRY_GUI_PATH, "pdf_checker.launcher", 2),
        (ENTRY_CLI_PATH, "pdf_checker.cli", 0),
        (ENTRY_CLI_PATH, "pdf_checker.cli", 1),
    ],
)
def test_entry_wrapper_runtime_ordering_and_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    script_path: Path,
    target_module: str,
    exit_code: int,
) -> None:
    events: list[str] = []

    def _fake_freeze_support() -> None:
        events.append("freeze_support")

    def _fake_main() -> int:
        events.append(f"{target_module}.main")
        return exit_code

    monkeypatch.setattr(multiprocessing, "freeze_support", _fake_freeze_support)
    monkeypatch.setattr(f"{target_module}.main", _fake_main)

    with pytest.raises(SystemExit) as exc_info:
        runpy.run_path(str(script_path), run_name="__main__")

    assert exc_info.value.code == exit_code
    assert events == ["freeze_support", f"{target_module}.main"]


@pytest.mark.parametrize("script_path", [ENTRY_GUI_PATH, ENTRY_CLI_PATH])
def test_entry_wrapper_does_not_execute_when_imported(
    monkeypatch: pytest.MonkeyPatch,
    script_path: Path,
) -> None:
    called: list[str] = []
    monkeypatch.setattr(multiprocessing, "freeze_support", lambda: called.append("freeze_support"))

    namespace: dict[str, Any] = runpy.run_path(str(script_path), run_name="_imported_check")
    assert called == []
    assert "multiprocessing" in namespace
