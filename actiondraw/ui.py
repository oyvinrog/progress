"""UI creation functions for ActionDraw."""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QUrl
from PySide6.QtGui import QIcon
from PySide6.QtQml import QQmlApplicationEngine

from .model import DiagramModel
from .markdown_image_paster import MarkdownImagePaster
from .markdown_preview_formatter import MarkdownPreviewFormatter
from .markdown_pdf_exporter import MarkdownPdfExporter
from .markdown_syntax_highlighter import MarkdownHighlighterBridge
from .qml import ACTIONDRAW_QML_PATH, QML_DIR
from .theme import configure_actiondraw_theme
from .actionpaint import ActionPaintModel
from .causal_model import CausalModelModel
from .project_file_dialog import ProjectFileDialog


def create_actiondraw_window(
    diagram_model: DiagramModel,
    task_model,
    project_manager=None,
    markdown_note_manager=None,
    markdown_image_paster=None,
    tab_model=None,
) -> QQmlApplicationEngine:
    """Create and return a QQmlApplicationEngine hosting the ActionDraw UI."""
    from .markdown_note_manager import MarkdownNoteManager

    configure_actiondraw_theme()
    engine = QQmlApplicationEngine()
    project_file_dialog = ProjectFileDialog(project_manager, engine)
    engine._project_file_dialog = project_file_dialog
    engine.rootContext().setContextProperty("projectFileDialog", project_file_dialog)
    from .server import ActionDrawServer
    server = ActionDrawServer(project_manager, engine) if project_manager else None
    engine._actiondraw_server = server
    engine.rootContext().setContextProperty("actiondrawServer", server)
    if markdown_note_manager is None:
        markdown_note_manager = MarkdownNoteManager(diagram_model, project_manager)
    if markdown_image_paster is None:
        markdown_image_paster = MarkdownImagePaster()
    action_paint_model = ActionPaintModel(tab_model=tab_model)
    causal_model = CausalModelModel(tab_model=tab_model, mindmap=project_manager.mindmap if project_manager else None)
    causal_model.setParent(engine)
    markdown_preview_formatter = MarkdownPreviewFormatter()
    markdown_pdf_exporter = MarkdownPdfExporter(markdown_image_paster)
    markdown_highlighter_bridge = MarkdownHighlighterBridge()
    engine.rootContext().setContextProperty("diagramModel", diagram_model)
    engine.rootContext().setContextProperty("taskModel", task_model)
    engine.rootContext().setContextProperty("projectManager", project_manager)
    engine.rootContext().setContextProperty("markdownNoteManager", markdown_note_manager)
    engine.rootContext().setContextProperty("markdownImagePaster", markdown_image_paster)
    engine.rootContext().setContextProperty("markdownPreviewFormatter", markdown_preview_formatter)
    engine.rootContext().setContextProperty("markdownPdfExporter", markdown_pdf_exporter)
    engine.rootContext().setContextProperty("markdownHighlighterBridge", markdown_highlighter_bridge)
    engine.rootContext().setContextProperty("tabModel", tab_model)
    engine.rootContext().setContextProperty("actionPaintModel", action_paint_model)
    engine.rootContext().setContextProperty("mindmapController", project_manager.mindmap if project_manager else None)
    engine._markdown_note_manager = markdown_note_manager
    engine._markdown_image_paster = markdown_image_paster
    engine._markdown_preview_formatter = markdown_preview_formatter
    engine._markdown_pdf_exporter = markdown_pdf_exporter
    engine._markdown_highlighter_bridge = markdown_highlighter_bridge
    engine._action_paint_model = action_paint_model
    engine._causal_model = causal_model
    engine.rootContext().setContextProperty("causalModel", causal_model)
    engine.addImportPath(str(QML_DIR))
    engine.load(QUrl.fromLocalFile(str(ACTIONDRAW_QML_PATH)))
    if engine.rootObjects():
        project_file_dialog.set_window(engine.rootObjects()[0])
    return engine


def main() -> int:
    """Main entry point for ActionDraw standalone mode."""
    from PySide6.QtWidgets import QApplication
    from task_model import TaskModel, ProjectManager, TabModel

    smoke_mode = "--smoke" in sys.argv or os.environ.get("ACTIONDRAW_SMOKE") == "1"

    if sys.platform == "win32":
        # Give the taskbar a stable identity before Qt creates any windows.
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("oyvinrog.ActionDraw")

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)

    app.setApplicationName("actiondraw")
    app.setDesktopFileName("actiondraw")
    app.setWindowIcon(QIcon(str(QML_DIR / "icons" / "actiondraw.png")))

    task_model = TaskModel()
    diagram_model = DiagramModel(task_model=task_model)
    tab_model = TabModel()
    project_manager = ProjectManager(task_model, diagram_model, tab_model)

    engine = create_actiondraw_window(
        diagram_model,
        task_model,
        project_manager,
        tab_model=tab_model,
    )
    if not engine.rootObjects():
        return 1

    if smoke_mode:
        return 0

    # Load file from command line argument if provided
    if len(sys.argv) > 1:
        file_path = sys.argv[1]
        # Handle file:// URLs
        if file_path.startswith("file://"):
            file_path = file_path[7:]
        if os.path.exists(file_path):
            project_manager.loadProject(file_path)

    app.aboutToQuit.connect(project_manager.scrubProjectData)
    return app.exec()
