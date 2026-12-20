"""Packaging regression tests."""

import re
from pathlib import Path
from typing import Set

RUNTIME_ROOT_MODULES = {
    "eff_diceware",
    "markdown_note_editor",
    "progress_crypto",
    "task_model",
}

DEV_ROOT_MODULES = {
    "actionpaint",
    "bump_version",
    "run_actiondraw",
    "validate_actiondraw",
}


def _read_setuptools_py_modules() -> Set[str]:
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r"py-modules\s*=\s*\[(.*?)\]", pyproject, flags=re.DOTALL)
    assert match is not None, "py-modules is missing from pyproject.toml"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def _repo_root_modules() -> Set[str]:
    return {path.stem for path in Path(".").glob("*.py")}


def test_all_root_modules_are_classified():
    known_modules = RUNTIME_ROOT_MODULES | DEV_ROOT_MODULES
    unclassified = _repo_root_modules() - known_modules
    assert not unclassified, f"Unclassified repo-root modules: {sorted(unclassified)}"


def test_runtime_top_level_modules_are_packaged():
    modules = _read_setuptools_py_modules()
    assert modules == RUNTIME_ROOT_MODULES, (
        "tool.setuptools.py-modules does not match audited runtime modules. "
        f"Expected {sorted(RUNTIME_ROOT_MODULES)}, got {sorted(modules)}"
    )


def test_packaged_root_modules_have_files_and_exclude_dev_scripts():
    repo_modules = _repo_root_modules()
    modules = _read_setuptools_py_modules()

    missing_files = modules - repo_modules
    assert not missing_files, f"Packaged modules missing files: {sorted(missing_files)}"

    packaged_dev_modules = modules & DEV_ROOT_MODULES
    assert not packaged_dev_modules, (
        f"Development-only modules should not be packaged: {sorted(packaged_dev_modules)}"
    )


def test_priorityplot_script_is_declared():
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert 'priorityplot = "actiondraw.priorityplot.app:main"' in pyproject


def test_markdown_pdf_exporter_module_exists_in_package():
    assert Path("actiondraw/markdown_pdf_exporter.py").is_file()


def test_pdf_export_keeps_runtime_dependencies_qt_only():
    pyproject = Path("pyproject.toml").read_text(encoding="utf-8")
    assert 'PySide6>=6.6,<7' in pyproject
    assert "reportlab" not in pyproject
    assert "weasyprint" not in pyproject
    assert "pandoc" not in pyproject


def test_mcp_runtime_and_dependencies_are_removed():
    dependency_manifests = (
        Path("pyproject.toml").read_text(encoding="utf-8"),
        Path("requirements.txt").read_text(encoding="utf-8"),
        Path("requirements-dev.txt").read_text(encoding="utf-8"),
    )
    for manifest in dependency_manifests:
        assert "mcp" not in manifest.lower()
        assert "uvicorn" not in manifest.lower()
    assert not Path("actiondraw/mcp_server.py").exists()


def test_desktop_entry_uses_packaged_icon_name():
    desktop_entry = Path("packaging/actiondraw.desktop").read_text(encoding="utf-8")
    assert "Icon=actiondraw" in desktop_entry
    assert "StartupWMClass=actiondraw" in desktop_entry


def test_debian_icon_assets_exist():
    for rel_path in (
        "packaging/icons/hicolor/256x256/apps/actiondraw.png",
        "packaging/icons/hicolor/512x512/apps/actiondraw.png",
    ):
        assert Path(rel_path).is_file(), f"Missing icon asset: {rel_path}"


def test_build_deb_workflow_installs_icons():
    workflow = Path(".github/workflows/build-deb.yml").read_text(encoding="utf-8")
    assert "permissions:" in workflow
    assert "contents: write" in workflow
    assert "run: ./tools/build_deb.sh" in workflow


def test_build_deb_script_installs_icons():
    script = Path("tools/build_deb.sh").read_text(encoding="utf-8")
    assert 'mkdir -p "$PKG_ROOT/usr/share/icons/hicolor/256x256/apps"' in script
    assert 'mkdir -p "$PKG_ROOT/usr/share/icons/hicolor/512x512/apps"' in script
    assert 'cp packaging/icons/hicolor/256x256/apps/actiondraw.png "$PKG_ROOT/usr/share/icons/hicolor/256x256/apps/"' in script
    assert 'cp packaging/icons/hicolor/512x512/apps/actiondraw.png "$PKG_ROOT/usr/share/icons/hicolor/512x512/apps/"' in script


def test_bundled_pyplane_and_mindmap_resources_are_packaged():
    pyproject = Path("pyproject.toml").read_text()
    assert '"actiondraw._vendor.pyplane"' in pyproject
    assert '"LICENSE", "UPSTREAM.md"' in pyproject
    assert Path("actiondraw/_vendor/pyplane/LICENSE").is_file()
    assert Path("actiondraw/qml_ui/components/MindMapPane.qml").is_file()


def test_mindmap_svg_assets_are_valid_and_included_in_distributions():
    import xml.etree.ElementTree as ET

    config = Path('pyproject.toml').read_text().split('[tool.setuptools.package-data]', 1)[1]
    package = Path('actiondraw')
    match = re.search(r'actiondraw\s*=\s*\[(.*?)\]', config, re.DOTALL)
    assert match is not None
    patterns = re.findall(r'"([^"]+)"', match.group(1))
    packaged = {path for pattern in patterns for path in package.glob(pattern)}
    icons = set((package / 'qml_ui' / 'icons').glob('*.svg'))
    assert icons and icons <= packaged
    manifest = Path('MANIFEST.in').read_text()
    assert 'recursive-include actiondraw/qml_ui *.svg' in manifest
    for icon in icons:
        svg = ET.parse(icon).getroot()
        assert svg.tag == '{http://www.w3.org/2000/svg}svg'
        assert svg.get('viewBox') == '0 0 24 24'


def test_actiondraw_startup_icon():
    import subprocess
    import sys

    # Isolate the process-wide desktop identity from the shared Qt test app.
    subprocess.run(
        [sys.executable, "-c", """
from PySide6.QtWidgets import QApplication
from actiondraw.ui import main

app = QApplication(["actiondraw"])
assert main() == 0
assert app.applicationName() == app.desktopFileName() == "actiondraw"
assert not app.windowIcon().pixmap(32, 32).isNull()
""", "--smoke"],
        check=True,
        timeout=30,
    )
