"""Global mindmap integration, persistence and real QML interaction tests."""
import copy
import json
import math
import time
from pathlib import Path
import uuid

import pytest
from PySide6.QtCore import Q_ARG, QCoreApplication, QEvent, QMetaObject, QObject, QPoint, Qt, QUrl
from PySide6.QtGui import QGuiApplication
from PySide6.QtTest import QTest
from PySide6.QtQml import QQmlProperty, qmlContext

from actiondraw.model import DiagramModel
from actiondraw.mindmap import MindMapController
from progress_crypto import EncryptionCredentials, decrypt_project_data
from task_model import ProjectManager, TabModel, TaskModel


def native_editor(window):
    """Find the project-owned native dialog outside the QML object tree."""
    pane = window.findChild(QObject, 'mindmapPane')
    return pane.property('controller').node_editor()


def key_target(window):
    """QTest targets are explicit: send typing to the native dialog when open."""
    from PySide6.QtCore import QCoreApplication
    QCoreApplication.processEvents()
    pane = window.findChild(QObject, 'mindmapPane')
    controller = pane.property('controller') if pane else None
    if controller and controller.editorVisible:
        editor = controller.node_editor()
        return editor.focusWidget() or editor
    return window


@pytest.fixture
def project(app):
    tasks = TaskModel()
    tabs = TabModel()
    tabs.addTab("Main")
    diagram = DiagramModel(tasks)
    pm = ProjectManager(tasks, diagram, tabs)
    return pm, tabs, tasks, diagram


def test_windows_thought_title_contrast(app):
    from actiondraw.mindmap_node_editor import _style_windows_title

    controller = MindMapController()
    editor = controller.node_editor()
    title = editor.title
    _style_windows_title(title)
    title.setText('New thought')
    title.selectAll()
    selected = title.grab().toImage()
    QTest.keyClicks(title, 'My idea')
    assert title.text() == 'My idea'
    typed = title.grab().toImage()

    # Check the painted field, since a native style can ignore palette colors.
    def row_colors(image):
        return [image.pixelColor(x, image.height() // 2)
                for x in range(image.width())]

    assert editor.palette().highlight().color() in row_colors(selected)
    colors = row_colors(typed)
    assert colors.count(editor.palette().base().color()) > len(colors) // 2
    assert any(color.lightness() > 180 for color in colors[5:-5])


def thought(controller, text='Secret thought', note='Secret note'):
    controller.addThought(False)
    controller.editSelected(text, note)
    return controller.selectedId


@pytest.mark.parametrize('route', ['select', 'activity', 'kanban', 'reminder'])
def test_node_visits_record_parent_tab_without_switching(project, route):
    pm, tabs, _, _ = project
    m = pm.mindmap
    tabs.addTab('Other')
    owners = [m.map.find(next(key for key, value in m.links.items() if value == tab.id))
              for tab in tabs.getAllTabs()]
    children = [owner.add_child('Branch').add_child('Leaf') for owner in owners]
    notifications = []
    tabs.recentTabsChanged.connect(lambda: notifications.append(tabs.recentTabIndices))

    for index in [0, 1, 0]:
        node = children[index]
        if route == 'select':
            m.select(node.id)
        elif route == 'activity':
            m.setActivityFilter('plan:' + node.id)
        elif route == 'kanban':
            pm.openKanbanItem('node:' + node.id)
        else:
            m.reveal_reminder(node.id)
        assert tabs.recentTabIndices[0] == index
        assert tabs.currentTabIndex == 0

    assert tabs.recentTabIndices == [0, 1]
    assert notifications[-1] == [0, 1]
    m.select('missing-node')
    assert tabs.recentTabIndices == [0, 1]


def test_tab_connections_keep_mindmap_metaobject_static(app):
    tabs = TabModel()
    tabs.addTab("Main")
    controller = MindMapController(tabs)
    # QML caches the controller's Qt API across instances and engines. Signal
    # connections must not add an instance-specific dynamic metaobject.
    meta = controller.metaObject()
    static_meta = MindMapController.staticMetaObject
    assert meta.methodOffset() == static_meta.methodOffset()
    assert meta.methodCount() == static_meta.methodCount()
    tabs.addTab('Connected tab')
    tab = tabs.getAllTabs()[-1]
    node_id = next(key for key, value in controller.links.items() if value == tab.id)
    assert controller.map.find(node_id).text == tab.name


def test_mindmap_nodes_report_non_blank_notes_and_reserve_icon_space(project):
    m = project[0].mindmap
    root = m.map.root
    m.select(root.id)

    m.editSelected('A sufficiently long mindmap node title', '')
    plain = next(node for node in m.nodes if node['id'] == root.id)
    assert not plain['hasNote']

    m.editSelected(root.text, '   \n\t')
    whitespace = next(node for node in m.nodes if node['id'] == root.id)
    assert not whitespace['hasNote']
    assert whitespace['width'] == plain['width']

    m.editSelected(root.text, 'A useful note')
    noted = next(node for node in m.nodes if node['id'] == root.id)
    assert noted['hasNote']
    assert noted['width'] == plain['width'] + 20

    m.editSelected(root.text, '')
    cleared = next(node for node in m.nodes if node['id'] == root.id)
    assert not cleared['hasNote']
    assert cleared['width'] == plain['width']


def test_branch_export_clipboard_and_files_include_hidden_descendants(project, app, tmp_path):
    m = project[0].mindmap
    branch = m.map.root.add_child('Launch & learn')
    child = branch.add_child('Skriv øvelse')
    child.add_child('Leaf <done>')
    branch.folded = True
    m._priority_filter = 0.0
    m.select(branch.id)
    before = m.to_dict()
    history = (len(m._undo), len(m._redo))

    assert m.copyBranchAsText(branch.id)
    assert QGuiApplication.clipboard().text() == (
        'Launch & learn\n  Skriv øvelse\n    Leaf <done>'
    )
    assert m.copyBranchAsOpml(branch.id)
    clipboard_opml = QGuiApplication.clipboard().text()
    assert '&amp;' in clipboard_opml and '&lt;done&gt;' in clipboard_opml
    assert [entry['text'] for entry in m._clipboard_outline()] == [
        'Launch & learn', 'Skriv øvelse', 'Leaf <done>'
    ]

    plain_path = tmp_path / 'plain.opml'
    url_path = tmp_path / 'url.opml'
    assert m.saveBranchAsOpml(branch.id, str(plain_path))
    assert m.saveBranchAsOpml(branch.id, QUrl.fromLocalFile(str(url_path)).toString())
    assert plain_path.read_text(encoding='utf-8') == url_path.read_text(encoding='utf-8')
    assert plain_path.read_bytes().decode('utf-8').startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert m.to_dict() == before and (len(m._undo), len(m._redo)) == history


def test_branch_export_reports_invalid_nodes_and_write_failures(project, tmp_path):
    m = project[0].mindmap
    errors = []
    m.errorOccurred.connect(errors.append)

    assert not m.copyBranchAsText('missing-node')
    assert 'no longer exists' in errors[-1]
    assert not m.saveBranchAsOpml(m.map.root.id, str(tmp_path / 'missing' / 'file.opml'))
    assert errors[-1].startswith('Could not export OPML:')


def test_copy_selected_exports_top_level_branches_for_paste(project, app):
    m = project[0].mindmap
    first = m.map.root.add_child('First')
    first.add_child('First child')
    second = m.map.root.add_child('Second')
    nested = second.add_child('Nested selection')
    m.select(first.id)
    m.select(second.id, 'add')
    m.select(nested.id, 'add')

    assert m.copySelected()
    assert QGuiApplication.clipboard().text() == (
        'First\n  First child\nSecond\n  Nested selection'
    )

    m.select(m.map.root.id)
    assert m.pasteSelected()
    assert [node.text for node in m.map.root.children[-2:]] == ['First', 'Second']
    assert [node.text for node in m.map.root.children[-1].children] == ['Nested selection']


def test_qml_branch_export_actions_use_toolbar_and_context_targets(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    toolbar_branch = m.map.root.add_child('Toolbar branch')
    toolbar_branch.add_child('Toolbar child')
    context_branch = m.map.root.add_child('Context branch')
    context_branch.add_child('Context child')
    m.select(toolbar_branch.id)

    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(100)

    assert QMetaObject.invokeMethod(
        window.findChild(QObject, 'mindmapCopyBranchText'), 'triggered'
    )
    assert QGuiApplication.clipboard().text() == 'Toolbar branch\n  Toolbar child'

    node_menu = window.findChild(QObject, 'mindmapNodeMenu')
    node_menu.setProperty('targetNodeId', context_branch.id)
    assert QMetaObject.invokeMethod(
        window.findChild(QObject, 'mindmapContextCopyBranchOpml'), 'triggered'
    )
    assert [entry['text'] for entry in m._clipboard_outline()] == [
        'Context branch', 'Context child'
    ]

    export_dialog = window.findChild(QObject, 'branchOpmlExportDialog')
    assert export_dialog.property('defaultSuffix') == 'opml'
    assert QMetaObject.invokeMethod(
        window.findChild(QObject, 'mindmapSaveBranchOpml'), 'triggered'
    )
    QTest.qWait(30)
    assert export_dialog.property('visible')
    QMetaObject.invokeMethod(export_dialog, 'reject')
    window.close()


def test_type_search_matches_cycles_and_reveals(project):
    m = project[0].mindmap
    branch = m.map.root.add_child('People')
    first = branch.add_child('Guest')
    second = branch.add_child('Invite guests')
    branch.add_child('Other', note='guest')
    branch.folded = True
    revealed = []
    m.revealNode.connect(revealed.append)
    history = len(m._undo)
    m.searchText('GUEST')
    assert m.selectedId == first.id
    assert not branch.folded
    assert revealed[-1] == first.id
    assert m.searchMatchCount == 2 and m.searchMatchPosition == 1
    m.navigateSearch(1)
    assert m.selectedId == second.id and m.searchMatchPosition == 2
    m.searchText('guests')
    assert m.selectedId == second.id and m.searchMatchCount == 1
    m.searchText('guest')
    assert m.selectedId == second.id
    m.navigateSearch(1)
    assert m.selectedId == first.id
    m.navigateSearch(-1)
    assert m.selectedId == second.id
    count = len(revealed)
    m.searchText('missing')
    assert m.searchMatchCount == 0 and m.searchMatchPosition == 0
    assert m.selectedId == second.id and len(revealed) == count
    m.clearSearch()
    assert m.searchQuery == '' and m.searchMatchCount == 0
    assert len(m._undo) == history
    assert 'searchQuery' not in m.to_dict()


def test_type_search_scope_and_reset(project):
    m = project[0].mindmap
    node_id, tab_id = next(iter(m.links.items()))
    scoped = m.map.find(node_id)
    inside = scoped.add_child('Guest inside')
    m.map.root.add_child('Guest outside')
    m.searchText('guest')
    assert m.searchMatchCount == 2
    m.set_scope(tab_id)
    assert m.searchQuery == ''
    m.searchText('guest')
    assert m.searchMatchCount == 1 and m.selectedId == inside.id
    m.searchText(scoped.text)
    assert m.selectedId == scoped.id
    m.load(m.to_dict())
    assert m.searchQuery == ''


def test_qml_type_search_keyboard_and_focus(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    branch = m.map.root.add_child('People')
    first = branch.add_child('Guest one')
    second = branch.add_child('Guest two')
    branch.folded = True
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def type_text(text):
        for character in text:
            QTest.keyClick(key_target(window), character)

    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find(child, name)
            if found is not None:
                return found

    pane = window.findChild(QObject, 'mindmapPane')
    indicator = window.findChild(QObject, 'mindmapSearchIndicator')
    pane.setProperty('zoom', 1.2)
    pane.setProperty('panX', -10000)
    type_text('guest')
    QTest.qWait(30)
    assert m.searchQuery == 'guest' and m.selectedId == first.id
    assert indicator.property('visible') and '1/2' in indicator.property('text')
    first_highlight = find(window.contentItem(), 'mindmapSearchHighlight_' + first.id)
    second_highlight = find(window.contentItem(), 'mindmapSearchHighlight_' + second.id)
    assert first_highlight.isVisible() and not second_highlight.isVisible()
    assert QQmlProperty.read(first_highlight, 'border.color').name() == '#ffbf47'
    assert QQmlProperty.read(first_highlight, 'border.width') * pane.property('zoom') == pytest.approx(4)
    assert pane.property('zoom') == 1.2 and pane.property('panX') != -10000
    viewport = window.findChild(QObject, 'mindmapViewport')
    box = m._layout()[first]
    left = viewport.width() / 2 + pane.property('panX') + box.x * 1.2
    top = viewport.height() / 2 + pane.property('panY') + box.y * 1.2
    assert 0 <= left <= viewport.width() - box.width * 1.2
    assert 0 <= top <= viewport.height() - box.height * 1.2
    assert not branch.folded
    QTest.keyClick(key_target(window), Qt.Key_Return)
    assert m.selectedId == second.id
    assert not first_highlight.isVisible() and second_highlight.isVisible()
    QTest.keyClick(key_target(window), Qt.Key_Return, Qt.ShiftModifier)
    assert m.selectedId == first.id
    assert first_highlight.isVisible() and not second_highlight.isVisible()
    QTest.keyClick(key_target(window), Qt.Key_Space)
    assert m.searchQuery == 'guest '
    QTest.keyClick(key_target(window), Qt.Key_Backspace)
    assert m.searchQuery == 'guest'
    pan = (pane.property('panX'), pane.property('panY'))
    type_text('zzz')
    assert 'No matches' in indicator.property('text')
    assert m.selectedId == first.id
    assert not first_highlight.isVisible() and not second_highlight.isVisible()
    assert (pane.property('panX'), pane.property('panY')) == pan
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    assert not m.searchQuery and not indicator.property('visible')
    assert not first_highlight.isVisible() and not second_highlight.isVisible()
    m.cutSelected()
    type_text('guest')
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    assert m.canPaste
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    assert not m.canPaste
    type_text('guest')
    QTest.keyClick(key_target(window), Qt.Key_B, Qt.ControlModifier)
    assert m.map.find(m.selectedId).style.bold and m.searchQuery == 'guest'
    QTest.keyClick(key_target(window), Qt.Key_F2)
    QTest.qWait(30)
    assert not m.searchQuery
    type_text('editing')
    assert not m.searchQuery
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    QTest.qWait(30)
    type_text('guest')
    window.findChild(QObject, 'mindmapActionsButton').forceActiveFocus()
    assert not m.searchQuery
    window.findChild(QObject, 'mindmapActionsButton').setProperty('focus', False)
    pane.forceActiveFocus()
    assert pane.property('shortcutsEnabled')
    type_text('x')
    QTest.keyClick(key_target(window), Qt.Key_Backspace)
    assert not m.searchQuery
    m.select(branch.id)
    QTest.keyClick(key_target(window), Qt.Key_Space)
    assert branch.folded
    before = len(list(m.map.walk()))
    QTest.keyClick(key_target(window), Qt.Key_Return)
    QTest.qWait(30)
    assert len(list(m.map.walk())) == before + 1
    assert native_editor(window).property('visible')
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    QTest.qWait(30)
    type_text('guest')
    m.set_scope(next(iter(m.links.values())))
    assert not m.searchQuery and not indicator.property('visible')
    type_text('guest')
    m.load(m.to_dict())
    assert not m.searchQuery and not indicator.property('visible')
    QTest.qWait(30)
    type_text('guest')
    pane.setProperty('visible', False)
    assert not m.searchQuery
    window.close()


def priority_tasks(tabs, values):
    while len(tabs.getAllTabs()) < len(values):
        tabs.addTab('Priority task ' + str(len(tabs.getAllTabs())))
    ids = [tab.id for tab in tabs.getAllTabs()]
    for tab_id, value in zip(ids, values):
        index = next(i for i, tab in enumerate(tabs.getAllTabs()) if tab.id == tab_id)
        tabs.setPriorityPoint(index, math.e, value)
    return ids


@pytest.mark.parametrize('values,levels', [
    ([0, 1, 2, 3, 4, 5], [1, 1, 2, 2, 3, 3]),
    ([0, 0, 0, 1, 2, 3], [1, 1, 1, 2, 3, 3]),
    ([1, 1, 1, 1], [2, 2, 2, 2]),
    ([0], [2]),
    ([0, 5], [1, 3]),
])
def test_mindmap_priority_ranks(project, values, levels):
    pm, tabs, _, _ = project
    ids = priority_tasks(tabs, values)
    nodes = {pm.mindmap.links[n['id']]: n for n in pm.mindmap.nodes if n['isTab']}
    assert [nodes[key]['priorityLevel'] for key in ids] == levels
    assert [nodes[key]['priorityScore'] for key in ids] == pytest.approx(values)


@pytest.mark.parametrize('values', [[7], [2, 5], [1, 9, 3, 7, 5], [4, 4, 4, 4]])
def test_mindmap_top_three_badges_follow_priority_order(project, values):
    pm, tabs, _, _ = project
    priority_tasks(tabs, values)

    def ranks():
        return {pm.mindmap.links[n['id']]: n['priorityRank']
                for n in pm.mindmap.nodes if n['isTab']}

    order = [tab.id for tab in tabs.getAllTabs()]
    assert [ranks()[key] for key in order] == [1, 2, 3, 0, 0][:len(order)]
    tabs.setIncludeInPriorityPlot(0, False)
    assert ranks()[order[0]] == 0
    assert [ranks()[key] for key in order[1:]] == [1, 2, 3, 0][:len(order) - 1]


def test_mindmap_priority_scope_exclusion_and_updates(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    ids = priority_tasks(tabs, [0, 3, 6])
    linked = {tab_id: node_id for node_id, tab_id in m.links.items()}
    root = linked[ids[0]]
    m.moveNode(linked[ids[1]], root, 'child')
    m.select(root)
    note = thought(m)
    before = {n['id']: n['priorityLevel'] for n in m.nodes}
    ranks_before = {n['id']: n['priorityRank'] for n in m.nodes}
    assert before[note] == before[m.map.root.id] == 0
    assert ranks_before[note] == ranks_before[m.map.root.id] == 0
    m.set_scope(ids[0])
    assert all(n['priorityLevel'] == before[n['id']] for n in m.nodes)
    assert all(n['priorityRank'] == ranks_before[n['id']] for n in m.nodes)
    m.select(root)
    m.toggleFold()
    assert m.nodes[0]['priorityLevel'] == before[root]
    m.toggleFold()
    saved = m.to_dict()
    notifications = []
    m.sceneChanged.connect(lambda: notifications.append(True))
    index = next(i for i, tab in enumerate(tabs.getAllTabs()) if tab.id == ids[0])
    tabs.setPriorityPoint(index, math.e, 9)
    assert notifications
    assert next(n for n in m.nodes if n['id'] == root)['priorityLevel'] == 3
    assert next(n for n in m.nodes if n['id'] == root)['priorityRank'] == 1
    assert tabs.getAllTabs()[0].id == ids[0]
    notifications.clear()
    tabs.setPriorityPoint(0, math.e, 10)  # Same ordering still refreshes the scene.
    assert notifications
    assert next(n for n in m.nodes if n['id'] == root)['priorityScore'] == pytest.approx(10)
    tabs.setIncludeInPriorityPlot(0, False)
    node = next(n for n in m.nodes if n['id'] == root)
    assert node['priorityLevel'] == 0 and node['priorityScore'] is None
    assert node['priorityRank'] == 0
    assert m.to_dict() == saved


def test_qml_plot_and_mindmap_share_score_ranks_after_load_and_moves(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    priority_tasks(tabs, [1, 9, 5, 3])
    # Saved and manually arranged tab orders need not be sorted by score.
    tabs.setTabs(list(reversed(tabs.getAllTabs())))
    assert tabs.priorityRanks == [4, 3, 2, 1]
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    QMetaObject.invokeMethod(window, 'openPriorityPlotWindow')
    plot = window.property('priorityPlotWindowRef')

    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find(child, name)
            if found is not None:
                return found

    def check_ranks(expected):
        QTest.qWait(30)
        assert tabs.priorityRanks == expected
        nodes = {pm.mindmap.links[n['id']]: n for n in pm.mindmap.nodes if n['isTab']}
        for index, tab in enumerate(tabs.getAllTabs()):
            point = find(plot.contentItem(), 'priorityPlotPoint_' + str(index))
            rank = expected[index]
            assert point.property('priorityRank') == rank
            assert point.property('isTopPriority') == (1 <= rank <= 3)
            assert nodes[tab.id]['priorityRank'] == (rank if 1 <= rank <= 3 else 0)

    try:
        check_ranks([4, 3, 2, 1])
        tabs.moveTab(3, 0)
        check_ranks([1, 4, 3, 2])
        tabs.setIncludeInPriorityPlot(0, False)
        check_ranks([1, 2, 3, 0])
        tabs.setPriorityPoint(2, math.e, 10)
        check_ranks([1, 2, 3, 0])
        tabs.removeTab(0)
        check_ranks([1, 2, 0])
    finally:
        plot.close()
        window.close()


def test_qml_mindmap_priority_rendering(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    ids = priority_tasks(tabs, [0, 3, 6])
    m = pm.mindmap
    linked = {tab_id: node_id for node_id, tab_id in m.links.items()}
    high = linked[ids[2]]
    m.map.find(high).note = 'Keep this note'
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(message.toString() for message in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find(child, name)
            if found is not None:
                return found

    try:
        for tab_id, level, color in zip(ids, [1, 2, 3], ['#2b3e4c', '#294f6b', '#246594']):
            node_id = linked[tab_id]
            node = find(window.contentItem(), 'mindmapNode_' + node_id)
            assert node.property('color').name() == color
            bars = find(node, 'mindmapPriority_' + node_id)
            assert bars.isVisible() and bars.property('level') == level
            badge = find(node, 'mindmapPriorityRank_' + node_id)
            assert badge.isVisible() and badge.property('rank') == 4 - level
            assert badge.x() + badge.width() <= bars.x()
            filled = [child for child in bars.childItems()
                      if child.property('color') is not None and child.property('color').alpha() > 0]
            assert len(filled) == level
        m.select(high)
        QTest.qWait(20)
        node = find(window.contentItem(), 'mindmapNode_' + high)
        assert node.property('selected')
        assert QQmlProperty.read(node, 'border.width') == 2
        assert QQmlProperty.read(node, 'border.color').name() == '#a5d9ff'
        tooltip = node.findChild(QObject, 'mindmapTooltip_' + high)
        assert 'Relative priority: Higher · Score: 6.00' in tooltip.property('text')
        assert 'Priority rank: 1' in tooltip.property('text')
        assert m.map.find(high).text in tooltip.property('text')
        assert 'Keep this note' in tooltip.property('text')
        m.toggleCompleted()
        m.cutSelected()
        QTest.qWait(20)
        node = find(window.contentItem(), 'mindmapNode_' + high)
        assert node.opacity() == pytest.approx(0.45)
        checkbox = find(node, 'mindmapComplete_' + high)
        assert not checkbox.isVisible()
        mark = find(node, 'mindmapCompletedMark_' + high)
        assert mark.isVisible() and mark.property('text') == '✓'
        note = find(node, 'mindmapNoteIcon_' + high)
        assert mark.x() + mark.width() <= note.x()
        index = next(i for i, tab in enumerate(tabs.getAllTabs()) if tab.id == ids[2])
        tabs.setIncludeInPriorityPlot(index, False)
        QTest.qWait(20)
        node = find(window.contentItem(), 'mindmapNode_' + high)
        assert node.property('color').name() == '#254d6c'
        assert not find(node, 'mindmapPriority_' + high).isVisible()
        assert not find(node, 'mindmapPriorityRank_' + high).isVisible()
        assert not warnings
    finally:
        window.close()


def test_delete_linked_branch_restores_complete_tabs_and_preserves_survivor(project):
    pm, tabs, tasks, diagram = project
    tabs.addTab('Delete A')
    tabs.addTab('Delete B')
    pm.switchTab(1)
    tasks.addTask('Saved task')
    box = diagram.addBox(10, 20)
    # Materialize the editor's default note tabs before comparing saved content.
    diagram.from_dict(diagram.to_dict())
    deleted = tabs.getCurrentTabData()
    deleted.markdown_tabs = [{'name': 'Notes', 'text': 'Keep this text'}]
    deleted.goals = [{'title': 'A goal'}]
    deleted.icon = 'star'
    deleted.pinned = True
    deleted.kanban_status = 'ready'
    deleted.priority = 3
    pm.showMindmap()
    m = pm.mindmap
    a, b = [next(key for key, value in m.links.items() if value == tab.id)
            for tab in tabs.getAllTabs()[1:]]
    m.select(a)
    child = thought(m, 'Nested note')
    m.toggleCompleted()
    m.moveNode(b, child, 'child')
    m.select(a)
    m.select(b, 'toggle')  # An overlapping selection deletes each tab just once.
    m.cutSelected()
    before_map = m.to_dict()
    expected_tabs = copy.deepcopy(tabs.getAllTabs())
    m.deleteSelected()
    assert [tab.id for tab in tabs.getAllTabs()] == [expected_tabs[0].id]
    assert not m.canPaste and not m.cutNodeIds
    assert pm.mindmapVisible and m.selectedId == m.map.root.id
    assert m.map.find(a) is None and m.map.find(b) is None
    assert tasks.rowCount() == 0
    assert box not in {item['id'] for item in diagram.to_dict()['items']}
    tasks.addTask('Unrelated later edit')
    m.undo()
    assert m.to_dict() == before_map
    assert [tab.id for tab in tabs.getAllTabs()] == [tab.id for tab in expected_tabs]
    assert tabs.getAllTabs()[1:] == expected_tabs[1:]
    assert tabs.getAllTabs()[0].tasks['tasks'][0]['title'] == 'Unrelated later edit'
    assert tabs.getCurrentTabData().id == deleted.id
    assert tasks.to_dict()['tasks'][0]['title'] == 'Saved task'
    assert box in {item['id'] for item in diagram.to_dict()['items']}
    m.redo()
    assert tabs.tabCount == 1
    assert tasks.to_dict()['tasks'][0]['title'] == 'Unrelated later edit'
    m.undo()
    assert tabs.getAllTabs()[1:] == expected_tabs[1:]


def test_linked_deletion_last_tab_and_redo_are_atomic(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    tabs.addTab('Survivor')
    first = next(iter(m.links))
    m.select(first)
    m.deleteSelected()
    m.undo()
    tabs.removeTab(1)
    errors = []
    m.errorOccurred.connect(errors.append)
    m.redo()
    assert not errors
    assert tabs.tabCount == 0 and tabs.currentTabIndex == -1
    m.undo()
    assert tabs.tabCount == 1 and first in m.links
    m.select(first)
    m.deleteSelected()
    assert tabs.tabCount == 0 and not errors


def test_linked_deletion_persists_and_load_clears_tab_history(project, tmp_path, monkeypatch):
    pm, tabs, _, _ = project
    credentials = EncryptionCredentials(passphrase='mindmap-delete-test')
    monkeypatch.setattr(pm, '_prompt_encryption_credentials', lambda *a: credentials)
    tabs.addTab('Removed tab')
    removed_id = tabs.getAllTabs()[1].id
    m = pm.mindmap
    node_id = next(key for key, value in m.links.items() if value == removed_id)
    m.select(node_id)
    m.deleteSelected()
    path = tmp_path / 'deleted.progress'
    assert pm.saveProject(str(path))
    payload = decrypt_project_data(json.loads(path.read_text()), credentials)
    assert removed_id not in {tab['id'] for tab in payload['tabs']}
    assert node_id not in payload['mindmap']['tab_links']
    pm.loadProject(str(path))
    assert tabs.tabCount == 1 and m.map.find(node_id) is None
    assert not m.canUndo and not m.canRedo


def test_redo_removing_current_scope_returns_to_project_map(project):
    pm, tabs, _, _ = project
    tabs.addTab('Keep')
    m = pm.mindmap
    first = next(iter(m.links))
    m.select(first)
    m.deleteSelected()
    m.undo()
    pm.showTabMindmap()
    assert m.tabScoped
    m.redo()
    assert not m.tabScoped and pm.mindmapVisible
    assert m.view_root is m.map.root and m.selectedId == m.map.root.id


def test_qml_linked_delete_updates_sidebar_and_boards(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    name = 'Tab removed from every view'
    tabs.addTab(name)
    tab_id = tabs.getAllTabs()[1].id
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    QMetaObject.invokeMethod(window, 'openPriorityPlotWindow')
    QMetaObject.invokeMethod(window, 'openKanbanWindow')
    plot = window.property('priorityPlotWindowRef')
    board = window.property('kanbanWindowRef')
    pm.showMindmap()

    def contains(item, property_name):
        return (item.property(property_name) == name
                or any(contains(child, property_name) for child in item.childItems()))

    try:
        QTest.qWait(100)
        assert contains(window.contentItem(), 'dragTabName')
        assert contains(plot.contentItem(), 'text')
        assert contains(board.contentItem(), 'text')
        node_id = next(key for key, value in pm.mindmap.links.items() if value == tab_id)
        pm.mindmap.select(node_id)
        pm.mindmap.deleteSelected()
        QTest.qWait(100)
        assert not contains(window.contentItem(), 'dragTabName')
        assert not contains(plot.contentItem(), 'text')
        assert not contains(board.contentItem(), 'text')
        pm.mindmap.undo()
        QTest.qWait(100)
        assert contains(window.contentItem(), 'dragTabName')
        assert contains(plot.contentItem(), 'text')
        assert contains(board.contentItem(), 'text')
    finally:
        plot.close()
        board.close()
        plot.deleteLater()
        board.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        window.close()


def test_create_tab_preserves_thought_branch_and_history(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    parent = thought(m, 'Parent')
    node_id = thought(m, 'New workspace', 'Keep these notes')
    child = thought(m, 'Child')
    m.select(node_id)
    m.toggleFold()
    count = len(list(m.map.walk()))
    tab_count = tabs.tabCount
    current_tab = tabs.getCurrentTabData().id
    pm.showMindmap()
    assert m.canCreateTab
    m.createTabFromSelected()
    created = tabs.getAllTabs()[-1]
    assert tabs.tabCount == tab_count + 1
    assert created.name == 'New workspace'
    assert created.tasks == {'tasks': []}
    assert m.links[node_id] == created.id
    assert len(list(m.map.walk())) == count  # No automatic duplicate root node.
    assert m.map.find(node_id).parent.id == parent
    assert m.map.find(node_id).note == 'Keep these notes'
    assert m.map.find(child).parent.id == node_id
    assert m.map.find(node_id).folded
    assert m.selectedId == node_id and m.selectedNode['isTab']
    assert not m.canCreateTab
    assert pm.mindmapVisible and tabs.getCurrentTabData().id == current_tab
    assert pm.hasUnsavedChanges()
    m.undo()
    assert node_id not in m.links and m.canCreateTab
    assert tabs.tabCount == tab_count + 1  # Undo must not destroy project data.
    assert list(m.links.values()).count(created.id) == 1
    m.redo()
    assert m.links[node_id] == created.id
    assert len(list(m.map.walk())) == count
    payload = m.to_dict()
    m.load(payload)
    assert m.to_dict() == payload
    tabs.renameTab(tab_count, 'Renamed workspace')
    assert m.map.find(node_id).text == 'Renamed workspace'
    m.activate(node_id)
    assert tabs.getCurrentTabData().id == created.id
    assert pm.mindmapVisible and m.view_root.id == node_id


def test_create_tab_requires_one_unlinked_nonroot_node(project):
    m = project[0].mindmap
    tabs = project[1]
    count = tabs.tabCount
    assert not m.canCreateTab
    m.createTabFromSelected()
    m.select(next(iter(m.links)))
    assert not m.canCreateTab
    m.createTabFromSelected()
    first = thought(m, 'First')
    second = thought(m, 'Second')
    m.select(first, 'add')
    assert not m.canCreateTab
    m.createTabFromSelected()
    assert tabs.tabCount == count
    m.select(second)
    m.createTabFromSelected()
    m.createTabFromSelected()
    assert tabs.tabCount == count + 1
    standalone = MindMapController()
    thought(standalone)
    assert not standalone.canCreateTab
    standalone.createTabFromSelected()


@pytest.mark.parametrize('title', ['', '  Main  '])
def test_create_tab_uses_normal_tab_naming(project, title):
    m, tabs = project[0].mindmap, project[1]
    node_id = thought(m, title)
    m.createTabFromSelected()
    created = tabs.getAllTabs()[-1]
    assert created.name == (title.strip() or f'Goal {tabs.tabCount}')
    assert m.map.find(node_id).text == created.name
    assert m.links[node_id] == created.id
    assert len(set(m.links.values())) == tabs.tabCount


def test_tab_identity_reconciliation_and_history(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    first = tabs.getAllTabs()[0].id
    first_node = next(k for k, v in m.links.items() if v == first)
    m.select(first_node)
    child = thought(m)
    tabs.addTab('Main')
    second = tabs.getAllTabs()[1].id
    tabs.renameTab(0, 'Renamed')
    tabs.moveTab(0, 1)
    assert m.map.find(first_node).text == 'Renamed'
    assert m.map.find(child).parent.id == first_node
    pm.showMindmap()
    m.activate(first_node)
    assert tabs.getCurrentTabData().id == first
    assert pm.mindmapVisible and m.view_root.id == first_node
    pm.goBack()
    assert pm.mindmapVisible
    tabs.removeTab(1)
    assert first_node not in m.links
    assert m.map.find(first_node).text == 'Renamed'
    assert m.map.find(child).parent.id == first_node
    m.undo()
    m.redo()
    assert set(m.links.values()) == {second}
    assert m.map.find(child).note == 'Secret note'


def test_edit_move_fold_delete_and_cycle_guard(project):
    m = project[0].mindmap
    branch = thought(m, 'Branch')
    child = thought(m, 'Child')
    before = m.to_dict()
    errors = []
    m.errorOccurred.connect(errors.append)
    m.moveNode(branch, child, 'child')
    assert errors and m.to_dict() == before
    m.select(branch)
    m.toggleFold()
    assert child not in {n['id'] for n in m.nodes}
    m.undo()
    assert child in {n['id'] for n in m.nodes}
    tab_node = next(iter(m.links))
    m.moveNode(tab_node, branch, 'child')
    m.select(branch)
    m.deleteSelected()
    assert m.map.find(branch) is None
    assert project[1].tabCount == 0
    m.undo()
    assert m.map.find(branch) is not None
    m.moveNode(tab_node, m.map.root.id, 'child')
    m.select(branch)
    m.deleteSelected()
    assert m.map.find(child) is None
    m.undo()
    assert m.map.find(child).parent.id == branch
    m.setSide('left')
    assert m.map.find(branch).side == 'left'


def test_reordering_and_tab_label_editable(project):
    m = project[0].mindmap
    a = thought(m, 'A')
    m.select(m.map.root.id)
    b = thought(m, 'B')
    m.moveNode(b, a, 'before')
    assert m.map.root.children.index(m.map.find(b)) < m.map.root.children.index(m.map.find(a))
    m.moveNode(b, a, 'after')
    assert m.map.root.children.index(m.map.find(b)) > m.map.root.children.index(m.map.find(a))
    m.select(next(iter(m.links)))
    m.editSelected('Attempt to rename tab', 'Tab reasoning')
    assert m.selectedNode['text'] == 'Attempt to rename tab'
    assert m.selectedNode['note'] == 'Tab reasoning'


def test_sibling_reorder_preserves_branch_and_history(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    tab_node = m.map.find(next(iter(m.links)))
    a, b, c = [tab_node.add_child(text) for text in ('A', 'B', 'C')]
    child = b.add_child('Child', note='Keep this')
    b.folded = True
    m.select(b.id)
    m.toggleCompleted()
    before = m.to_dict()
    history = len(m._undo)
    m.reorderNodeAt(b.id, -10000)
    assert [n.id for n in tab_node.children] == [b.id, a.id, c.id]
    assert len(m._undo) == history + 1
    assert m.map.find(child.id).parent.id == b.id
    assert b.folded and b.id in m._completed
    assert m.links[tab_node.id] == tabs.getAllTabs()[0].id
    assert pm.hasUnsavedChanges()
    after = m.to_dict()
    m.undo()
    assert m.to_dict() == before
    m.redo()
    assert m.to_dict() == after
    m.load(after)
    assert m.to_dict() == after
    m.reorderNodeAt(b.id, 10000)
    assert [n.id for n in m.map.find(tab_node.id).children] == [a.id, c.id, b.id]
    m.reorderNode(b.id, -1)
    assert [n.id for n in m.map.find(tab_node.id).children] == [a.id, b.id, c.id]


def test_reorder_boundaries_and_scope(project):
    m = project[0].mindmap
    tab_id = next(iter(m.links))
    tab = m.map.find(tab_id)
    a = tab.add_child('A', side='right')
    b = tab.add_child('B', side='right')
    outside = m.map.root.add_child('Outside')
    m.set_scope(m.links[tab_id])
    before = m.to_dict()
    for node_id, direction in [(a.id, -1), (b.id, 1), (tab_id, 1), (outside.id, -1), ('missing', 1)]:
        assert not m.canReorderNode(node_id, direction)
        m.reorderNode(node_id, direction)
        if node_id in (tab_id, outside.id, 'missing'):
            m.reorderNodeAt(node_id, 10000)
    m.reorderNodeAt(a.id, m._layout()[a].center_y)
    assert m.to_dict() == before and not m.canUndo
    assert m.canReorderNode(a.id, 1)
    m.reorderNode(a.id, 1)
    assert tab.children == [b, a]
    assert a.parent is tab and b.parent is tab


def test_reorder_keeps_automatic_and_explicit_sides(project):
    from actiondraw._vendor.pyplane.layout import assigned_sides
    m = project[0].mindmap
    for i in range(7):
        m.map.root.add_child(str(i))
    m.map.root.children[-1].side = 'left'
    sides = assigned_sides(m.map)
    before_sides = {n.id: side for n, side in sides.items()}
    for side in ('left', 'right'):
        siblings = [n for n in m.map.root.children if sides[n] == side]
        source = siblings[-1]
        m.reorderNodeAt(source.id, -10000)
        actual = [n for n in m.map.root.children if n.side == side]
        assert actual == [source] + siblings[:-1]
        assert {n.id: s for n, s in assigned_sides(m.map).items()} == before_sides


@pytest.mark.parametrize('zoom,pan', [(1.0, 0), (0.55, 35)])
def test_qml_ctrl_drag_reorder_and_context_target(project, app, zoom, pan, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    parent = m.map.find(next(iter(m.links)))
    siblings = [parent.add_child(text) for text in ('A', 'B', 'C')]
    a, b, c = siblings
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')
    pane.setProperty('zoom', zoom)
    pane.setProperty('panX', pan - m._layout()[a].x * zoom)
    pane.setProperty('panY', pan)
    QTest.qWait(30)

    def find_item(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find_item(child, name)
            if found is not None:
                return found
        return None

    def center(node_id):
        item = find_item(window.contentItem(), 'mindmapNode_' + node_id)
        return item.mapToScene(item.boundingRect().center()).toPoint()

    start = center(c.id)
    destination = center(a.id) - QPoint(0, 35)
    QTest.mousePress(window, Qt.LeftButton, Qt.ControlModifier, start)
    QTest.mouseMove(window, start - QPoint(0, 15), 30)
    QTest.mouseMove(window, destination, 30)
    preview = pane.property('dropPreview')
    assert preview['targetId'] == a.id and preview['placement'] == 'before'
    QTest.mouseRelease(window, Qt.LeftButton, Qt.ControlModifier, destination)
    QTest.qWait(50)
    assert parent.children == [c, a, b]
    assert c.parent is parent and pm.mindmapVisible
    assert m.selectedIds == [c.id]
    # Ctrl+click still toggles, without moving anything.
    QTest.mouseClick(window, Qt.LeftButton, Qt.ControlModifier, center(a.id))
    assert set(m.selectedIds) == {c.id, a.id}
    assert m.selectedId == a.id
    # Right-click an already-selected node which is not the primary selection.
    QTest.mouseClick(window, Qt.RightButton, Qt.NoModifier, center(c.id))
    QTest.qWait(30)
    menu = window.findChild(QObject, 'mindmapNodeMenu')
    up = window.findChild(QObject, 'mindmapMoveUp')
    down = window.findChild(QObject, 'mindmapMoveDown')
    assert menu.property('targetNodeId') == c.id
    assert not up.property('enabled') and down.property('enabled')
    arrange = window.findChild(QObject, 'mindmapArrangeMenu')
    QMetaObject.invokeMethod(arrange, 'open')
    QTest.qWait(30)
    assert arrange.property('visible')
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     down.mapToScene(down.boundingRect().center()).toPoint())
    QTest.qWait(50)
    assert parent.children == [a, c, b]
    assert m.selectedId == c.id
    # A downward drag ignores horizontal movement and can finish in empty space.
    start = center(a.id)
    destination = center(b.id) + QPoint(35, 35)
    QTest.mousePress(window, Qt.LeftButton, Qt.ControlModifier, start)
    QTest.mouseMove(window, start + QPoint(0, 15), 30)
    QTest.mouseMove(window, destination, 30)
    QTest.mouseRelease(window, Qt.LeftButton, Qt.ControlModifier, destination)
    QTest.qWait(50)
    assert parent.children == [c, b, a]
    # Losing the mouse grab cancels the drag and restores layout bindings.
    before = m.to_dict()
    start = center(a.id)
    QTest.mousePress(window, Qt.LeftButton, Qt.ControlModifier, start)
    QTest.mouseMove(window, start - QPoint(0, 15), 30)
    QTest.mouseMove(window, start - QPoint(0, 70), 30)
    item = find_item(window.contentItem(), 'mindmapNode_' + a.id)
    area = find_item(item, 'mindmapNodeMouse_' + a.id)
    assert item.y() != m._layout()[a].y
    area.ungrabMouse()
    QTest.mouseRelease(window, Qt.LeftButton, Qt.ControlModifier, start - QPoint(0, 70))
    QTest.qWait(30)
    assert m.to_dict() == before
    assert item.y() == m._layout()[a].y
    # A subsequent relayout must still update the cancelled delegate.
    m.reorderNode(a.id, -1)
    QTest.qWait(30)
    item = find_item(window.contentItem(), 'mindmapNode_' + a.id)
    assert item.y() == m._layout()[a].y
    window.close()


def test_qml_ctrl_arrows_reorder_and_editor_isolation(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    parent = m.map.find(next(iter(m.links)))
    a, b, c = [parent.add_child(text) for text in ('A', 'B', 'C')]
    parent_id = parent.id
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    m.select(b.id)

    def order():
        return [n.id for n in m.map.find(parent_id).children]

    QTest.keyClick(key_target(window), Qt.Key_Up, Qt.ControlModifier)
    assert order() == [b.id, a.id, c.id] and m.selectedId == b.id
    before = m.to_dict()
    QTest.keyClick(key_target(window), Qt.Key_Up, Qt.ControlModifier)
    assert m.to_dict() == before  # Already first: no change.
    QTest.keyClick(key_target(window), Qt.Key_Down, Qt.ControlModifier)
    assert order() == [a.id, b.id, c.id] and m.selectedId == b.id
    QTest.keyClick(key_target(window), Qt.Key_Z, Qt.ControlModifier)
    assert order() == [b.id, a.id, c.id]
    QTest.keyClick(key_target(window), Qt.Key_Y, Qt.ControlModifier)
    assert order() == [a.id, b.id, c.id]
    QTest.keyClick(key_target(window), Qt.Key_Down)
    assert order() == [a.id, b.id, c.id] and m.selectedId == c.id
    QTest.keyClick(key_target(window), Qt.Key_Up)
    assert order() == [a.id, b.id, c.id] and m.selectedId == b.id
    QTest.keyClick(key_target(window), Qt.Key_F2)
    QTest.qWait(30)
    editor = native_editor(window)
    assert editor.property('visible')
    before = m.to_dict()
    QTest.keyClick(key_target(window), Qt.Key_Up, Qt.ControlModifier)
    QTest.keyClick(key_target(window), Qt.Key_Down, Qt.ControlModifier)
    assert m.to_dict() == before
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    window.close()


@pytest.mark.parametrize('tab_scoped', [False, True])
def test_qml_ctrl_left_right_moves_branch(project, app, tab_scoped, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    if tab_scoped:
        pm.showTabMindmap()
    else:
        pm.showMindmap()
    QTest.qWait(150)
    m.select(m.view_root.id)
    branch_id = thought(m, 'Moving branch')
    child_id = thought(m, 'Descendant')
    m.select(branch_id)
    QTest.qWait(150)
    window.findChild(QObject, 'mindmapPane').forceActiveFocus()
    revealed = []
    m.revealNode.connect(revealed.append)

    try:
        for key, side in ((Qt.Key_Left, 'left'), (Qt.Key_Right, 'right')):
            before = m.to_dict()
            QTest.keyClick(key_target(window), key, Qt.ControlModifier)
            branch = m.map.find(branch_id)
            child = m.map.find(child_id)
            assert branch.side == side
            assert branch.parent is m.view_root and child.parent is branch
            assert m.selectedIds == [branch_id]
            assert revealed[-1] == branch_id
            boxes = m._layout()
            assert (boxes[child].x < boxes[branch].x) == (side == 'left')
            after = m.to_dict()
            decoded, _ = m.decode(after)
            assert decoded.find(branch_id).side == side
            QTest.keyClick(key_target(window), Qt.Key_Z, Qt.ControlModifier)
            assert m.to_dict() == before and m.selectedId == branch_id
            QTest.keyClick(key_target(window), Qt.Key_Y, Qt.ControlModifier)
            assert m.to_dict() == after and m.selectedId == branch_id

        before = m.to_dict()
        QTest.keyClick(key_target(window), Qt.Key_Right)
        assert m.selectedId == child_id
        QTest.keyClick(key_target(window), Qt.Key_Left)
        assert m.selectedId == branch_id and m.to_dict() == before

        for node_id in (m.view_root.id, child_id):
            m.select(node_id)
            history_size = len(m._undo)
            for key in (Qt.Key_Left, Qt.Key_Right):
                QTest.keyClick(key_target(window), key, Qt.ControlModifier)
                assert m.to_dict() == before and len(m._undo) == history_size

        m.select(branch_id)
        QTest.keyClick(key_target(window), Qt.Key_F2)
        QTest.qWait(30)
        assert native_editor(window).property('visible')
        for key in (Qt.Key_Left, Qt.Key_Right):
            QTest.keyClick(key_target(window), key, Qt.ControlModifier)
            assert m.to_dict() == before
        QTest.keyClick(key_target(window), Qt.Key_Escape)
    finally:
        window.close()


def test_bookmark_history_and_navigation(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    root = m.map.root.id
    tab = next(iter(m.links))
    m.select(tab)
    child = thought(m, 'Child')
    m.toggleBookmark(child)
    m.toggleBookmark(root)
    assert [b['id'] for b in m.bookmarks] == [child, root]
    m.editSelected('Renamed', '')
    assert m.bookmarks[0]['path'].endswith('/ Renamed')
    m.moveNode(child, root, 'child')
    assert m.bookmarks[0]['path'] == 'Project / Renamed'
    m.toggleBookmark(child)
    assert [b['id'] for b in m.bookmarks] == [root]
    m.undo()
    assert [b['id'] for b in m.bookmarks] == [child, root]
    m.select(child)
    m.deleteSelected()
    assert [b['id'] for b in m.bookmarks] == [root]
    m.undo()
    assert [b['id'] for b in m.bookmarks] == [child, root]
    m.redo()
    assert [b['id'] for b in m.bookmarks] == [root]
    m.undo()
    pm.showTabMindmap()
    history = len(m._undo)
    m.jumpToBookmark(child)
    assert not m.tabScoped and m.selectedIds == [child]
    assert len(m._undo) == history
    m.toggleBookmark(tab)
    pm.showTabMindmap()
    m.jumpToBookmark(tab)
    assert m.tabScoped and m.selectedId == tab
    payload = m.to_dict()
    restored = MindMapController()
    restored.load(payload)
    assert restored.bookmarks == m.bookmarks
    payload.pop('bookmarks')
    restored.load(payload)
    assert restored.bookmarks == []
    m.load()
    assert m.bookmarks == []


@pytest.mark.parametrize('value', [None, {}, 'node', [42], [[]], ['missing'], 'duplicate'])
def test_bookmark_payload_validation(project, value):
    m = project[0].mindmap
    payload = m.to_dict()
    payload['bookmarks'] = [m.map.root.id] * 2 if value == 'duplicate' else value
    with pytest.raises(ValueError, match='bookmarks'):
        m.decode(payload)


def test_qml_bookmarks(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    tab = next(iter(m.links))
    m.select(tab)
    child = thought(m, 'Bookmarked child')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(x.toString() for x in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')

    def find_item(item, name):
        if item.objectName() == name:
            return item
        for nested in item.childItems():
            found = find_item(nested, name)
            if found is not None:
                return found

    def click(item):
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         item.mapToScene(item.boundingRect().center()).toPoint())
        QTest.qWait(50)

    try:
        row = window.findChild(QObject, 'mindmapBookmarks')
        assert not row.property('visible')
        m.select(child)
        click(window.findChild(QObject, 'mindmapActionsButton'))
        click(window.findChild(QObject, 'mindmapBookmark'))
        assert m.selectedNode['bookmarked'] and row.property('visible')
        icon = find_item(window.contentItem(), 'mindmapBookmarkIcon_' + child)
        assert icon.isVisible() and icon.property('text') == '\U0001f516'
        click(window.findChild(QObject, 'mindmapActionsButton'))
        click(window.findChild(QObject, 'mindmapBookmark'))
        assert not m.bookmarks and not row.property('visible')
        assert not find_item(window.contentItem(), 'mindmapBookmarkIcon_' + child).isVisible()
        click(window.findChild(QObject, 'mindmapActionsButton'))
        click(window.findChild(QObject, 'mindmapBookmark'))
        assert find_item(window.contentItem(), 'mindmapBookmarkIcon_' + child).isVisible()
        m.select(tab)
        m.toggleFold()
        history = len(m._undo)
        click(find_item(window.contentItem(), 'mindmapBookmark_' + child))
        assert not m.map.find(tab).folded and m.selectedIds == [child]
        assert len(m._undo) == history and pane.hasActiveFocus()
        # Context action targets the clicked node even with another primary selection.
        m.select(tab, 'toggle')
        m.select(child, 'add')
        assert m.selectedId == child
        menu = window.findChild(QObject, 'mindmapNodeMenu')
        menu.setProperty('targetNodeId', tab)
        QMetaObject.invokeMethod(window.findChild(QObject, 'mindmapBookmarkMenuItem'), 'triggered')
        assert [b['id'] for b in m.bookmarks] == [child, tab]
        m.toggleBookmark(m.map.root.id)
        pm.showTabMindmap()
        QTest.qWait(50)
        pane.setProperty('zoom', 0.7)
        click(find_item(window.contentItem(), 'mindmapBookmark_' + m.map.root.id))
        assert not m.tabScoped and m.selectedId == m.map.root.id
        assert pane.property('zoom') == pytest.approx(0.7)
        item = find_item(window.contentItem(), 'mindmapNode_' + m.selectedId)
        viewport = window.findChild(QObject, 'mindmapViewport')
        point = item.mapToItem(viewport, item.boundingRect().center())
        assert point.x() == pytest.approx(viewport.width() / 2)
        assert point.y() == pytest.approx(viewport.height() / 2)
        highlight = find_item(window.contentItem(), 'mindmapSearchHighlight_' + m.selectedId)
        assert highlight.isVisible() and highlight.opacity() == 1
        assert QQmlProperty.read(highlight, 'border.width') * pane.property('zoom') == pytest.approx(4)
        click(find_item(window.contentItem(), 'mindmapBookmark_' + tab))
        assert not m.tabScoped and m.selectedId == tab
        assert not highlight.isVisible()
        highlight = find_item(window.contentItem(), 'mindmapSearchHighlight_' + tab)
        assert highlight.isVisible()
        before = m.to_dict()
        QTest.qWait(2600)
        assert not highlight.isVisible()
        click(find_item(window.contentItem(), 'mindmapBookmark_' + tab))
        assert highlight.isVisible() and highlight.opacity() == 1
        assert m.to_dict() == before
        for i in range(12):
            m.select(m.map.root.id)
            node_id = thought(m, 'A long bookmark title ' + str(i))
            m.toggleBookmark(node_id)
        QTest.qWait(50)
        assert row.property('contentWidth') > row.width()
        assert not warnings, warnings
    finally:
        window.close()


def test_encrypted_roundtrip_dirty_and_scrub(project, tmp_path, monkeypatch):
    pm, tabs, _, _ = project
    credentials = EncryptionCredentials(passphrase='mindmap-test-passphrase')
    monkeypatch.setattr(pm, '_prompt_encryption_credentials', lambda *a: credentials)
    tab_root = next(iter(pm.mindmap.links))
    pm.mindmap.select(tab_root)
    node_id = thought(pm.mindmap)
    pm.mindmap.toggleBookmark(node_id)
    pm.mindmap.toggleCompleted()
    pm.mindmap.select(pm.mindmap.map.root.id)
    pm.mindmap.toggleFold()
    tab_id = tabs.getAllTabs()[0].id
    assert pm.hasUnsavedChanges()
    path = tmp_path / 'map.progress'
    assert pm.saveProject(str(path))
    assert not pm.hasUnsavedChanges()
    envelope = json.loads(path.read_text())
    assert 'Secret thought' not in path.read_text()
    payload = decrypt_project_data(envelope, credentials)
    assert payload['tabs'][0]['id'] == tab_id
    assert 'Secret thought' in payload['mindmap']['xml']
    assert payload['mindmap']['completed'] == [node_id]
    assert payload['mindmap']['bookmarks'] == [node_id]
    expected = pm.mindmap.to_dict()
    pm.loadProject(str(path))
    assert pm.mindmap.to_dict() == expected
    assert pm.mindmap.map.find(node_id).note == 'Secret note'
    assert tabs.getAllTabs()[0].id == tab_id
    assert not pm.hasUnsavedChanges()
    assert pm.mindmapVisible and not pm.mindmap.tabScoped
    pm.mindmap.select(node_id)
    pm.mindmap.editSelected('Changed', 'Changed note')
    assert pm.hasUnsavedChanges()
    pm.mindmap.undo()
    assert not pm.hasUnsavedChanges()
    pm.scrubProjectData()
    assert 'Secret' not in str(pm.mindmap.to_dict())
    assert pm.mindmap.to_dict()['completed'] == []
    assert pm.mindmap.bookmarks == []
    assert not pm.mindmap._view_selections
    assert not pm.mindmap.canUndo and not pm.mindmap.canRedo
    assert pm.mindmap.selectedId == pm.mindmap.map.root.id


@pytest.mark.parametrize('payload', [
    {'version': '1.0', 'tasks': {'tasks': []}, 'diagram': {'items': []}},
    {'version': '1.1', 'tabs': [{'name': 'A'}, {'name': 'A'}], 'active_tab': 1},
])
def test_legacy_project_migration(project, tmp_path, payload):
    pm, tabs, _, _ = project
    path = tmp_path / 'old.progress'
    path.write_text(json.dumps(payload))
    pm.loadProject(str(path))
    ids = [tab.id for tab in tabs.getAllTabs()]
    assert all(uuid.UUID(value) for value in ids)
    assert len(set(ids)) == len(ids)
    assert set(pm.mindmap.links.values()) == set(ids)
    assert not pm.hasUnsavedChanges()
    assert tabs.currentTabIndex == payload.get('active_tab', 0)
    assert pm.mindmapVisible and not pm.mindmap.tabScoped


@pytest.mark.parametrize('bad', [{}, {'version': 9}, {'version': 1, 'xml': '<bad>', 'tab_links': {}}, None])
def test_malformed_map_reports_load_error(project, tmp_path, bad):
    pm = project[0]
    errors, loaded = [], []
    pm.errorOccurred.connect(errors.append)
    pm.loadCompleted.connect(loaded.append)
    path = tmp_path / 'bad.progress'
    path.write_text(json.dumps({'version': '1.1', 'tabs': [{'name': 'A'}], 'mindmap': bad}))
    pm.loadProject(str(path))
    assert errors and not loaded


def test_payload_rejects_duplicate_links(project):
    m = project[0].mindmap
    child = thought(m)
    payload = m.to_dict()
    payload['tab_links'][child] = next(iter(m.links.values()))
    with pytest.raises(ValueError):
        MindMapController.decode(payload)


def test_qml_click_drag_back_and_shortcut_isolation(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    tabs.addTab('Second')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(m.toString() for m in messages))
    assert engine.rootObjects()
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')
    assert pane is not None
    # Locate actual painted delegate through the visual tree (Repeater owns it visually).
    def find_item(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            result = find_item(child, name)
            if result is not None:
                return result
        return None
    def center(node_id):
        item = find_item(window.contentItem(), 'mindmapNode_' + node_id)
        assert item is not None
        return item.mapToScene(item.boundingRect().center()).toPoint()
    m = pm.mindmap
    tab_id = tabs.getAllTabs()[1].id
    node_id = next(k for k, v in m.links.items() if v == tab_id)
    # Drag into blank space must not drill.
    start = center(node_id)
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(window, start + QPoint(30, 50), 30)
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, start + QPoint(30, 50))
    QTest.qWait(30)
    assert pm.mindmapVisible
    # Reparent a tab using the actual QML drag interaction.
    first_node = next(k for k, v in m.links.items() if v == tabs.getAllTabs()[0].id)
    start, destination = center(node_id), center(first_node)
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(window, start + QPoint(20, 0), 30)
    QTest.mouseMove(window, destination, 30)
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, destination)
    QTest.qWait(30)
    assert m.map.find(node_id).parent.id == first_node
    assert pm.mindmapVisible
    pane.setProperty('zoom', 0.55)
    pane.setProperty('panX', 35.0)
    QTest.qWait(30)
    QTest.mouseMove(window, center(node_id))
    QTest.qWait(900)  # A visible tooltip must not intercept tab activation.
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, center(node_id))
    QTest.qWait(30)
    assert pm.mindmapVisible and m.selectedId == node_id
    QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, center(node_id))
    QTest.qWait(30)
    assert pm.mindmapVisible and m.tabScoped
    assert tabs.getCurrentTabData().id == tab_id
    pm.goBack()
    QTest.qWait(30)
    assert pm.mindmapVisible
    assert pane.property('zoom') == 0.55 and pane.property('panX') == 35.0
    assert m.selectedId == node_id
    # Keyboard selection does not drill; Tab adds a thought beneath a tab.
    QTest.keyClick(key_target(window), Qt.Key_Left)
    assert m.selectedId == first_node and pm.mindmapVisible
    QTest.keyClick(key_target(window), Qt.Key_Tab)
    created = m.selectedId
    assert m.map.find(created).parent.id == first_node
    assert created not in m.links
    editor = native_editor(window)
    assert editor.property('visible')
    title = native_editor(window).title
    assert title.selectedText() == 'New thought'
    node_count = len(list(m.map.walk()))
    for character in 'first idea':
        QTest.keyClick(key_target(window), Qt.Key(ord(character.upper())))
    QTest.keyClick(key_target(window), Qt.Key_Return, Qt.ControlModifier)
    assert not editor.property('visible')
    assert m.map.find(created).text == 'first idea'
    assert len(list(m.map.walk())) == node_count
    # Focus returns to the map for immediately creating and naming the next sibling.
    QTest.keyClick(key_target(window), Qt.Key_Return)
    created = m.selectedId
    assert editor.property('visible')
    assert m.map.find(created).parent.id == first_node
    assert title.selectedText() == 'New thought'
    for character in 'second idea':
        QTest.keyClick(key_target(window), Qt.Key(ord(character.upper())))
    QTest.keyClick(key_target(window), Qt.Key_Return, Qt.ControlModifier)
    assert not editor.property('visible')
    assert m.map.find(created).text == 'second idea'
    assert len(list(m.map.walk())) == node_count + 1
    QTest.keyClick(key_target(window), Qt.Key_F2)
    QTest.keyClick(key_target(window), Qt.Key_Left)
    QTest.keyClick(key_target(window), Qt.Key_Return, Qt.ControlModifier)
    assert m.selectedId == created and pm.mindmapVisible
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    QTest.qWait(50)
    assert not editor.property('visible')
    # Navigation pans the selected node back into view without changing zoom.
    m.select(m.map.root.id)
    pane.setProperty('panX', -2000.0)
    pane.setProperty('panY', -2000.0)
    QTest.keyClick(key_target(window), Qt.Key_Right)
    assert m.selectedId == first_node
    viewport = window.findChild(QObject, 'mindmapViewport')
    selected_item = find_item(window.contentItem(), 'mindmapNode_' + first_node)
    selected_center = selected_item.mapToItem(viewport, selected_item.boundingRect().center())
    assert 0 < selected_center.x() < viewport.width()
    assert 0 < selected_center.y() < viewport.height()
    assert pane.property('zoom') == 0.55
    QTest.keyClick(key_target(window), Qt.Key_Return, Qt.ControlModifier)
    assert pm.mindmapVisible and m.tabScoped and tabs.getCurrentTabData().id == m.links[first_node]
    pm.goBack()
    QTest.qWait(30)
    # Ctrl+click selects a tab for adding thoughts; double-click opens the tab.
    m.select(m.map.root.id)
    QTest.mouseClick(window, Qt.LeftButton, Qt.ControlModifier, center(first_node))
    assert pm.mindmapVisible and m.selectedId == first_node
    # Map Delete cannot remove a selected diagram item.
    item_id = diagram.addBox(0, 0)
    window.setProperty('selectedItemId', item_id)
    count = diagram.rowCount()
    deletable = thought(m, "Delete me")
    QTest.keyClick(key_target(window), Qt.Key_Delete)
    assert m.map.find(deletable) is None
    assert diagram.rowCount() == count
    # Convert the selected thought with the actual toolbar control, staying in
    # the map until Open tab (or ordinary activation) is explicitly used.
    create_button = window.findChild(QObject, 'mindmapCreateTab')
    m.select(m.map.root.id)
    assert not create_button.property('enabled')
    convertible = thought(m, 'Created from mindmap')
    QTest.qWait(30)
    assert create_button.property('enabled')
    tab_count = tabs.tabCount
    QMetaObject.invokeMethod(window.findChild(QObject, 'mindmapActionsMenu'), 'open')
    QMetaObject.invokeMethod(window.findChild(QObject, 'mindmapTabsMenu'), 'open')
    QTest.qWait(30)
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     create_button.mapToScene(create_button.boundingRect().center()).toPoint())
    QTest.qWait(30)
    assert tabs.tabCount == tab_count + 1
    assert m.selectedId == convertible and m.selectedNode['isTab']
    assert pm.mindmapVisible
    assert not create_button.property('enabled')
    pm.scrubProjectData()
    QTest.qWait(30)
    assert not warnings, warnings
    window.close()


def test_notes_preserve_whitespace_in_save_and_history(project):
    m = project[0].mindmap
    text = "  indented\n\n    code\n"
    node_id = thought(m, "Notes", text)
    payload = m.to_dict()
    m.load(payload)
    assert m.map.find(node_id).note == text
    m.select(node_id)
    m.editSelected("Notes", "other")
    m.undo()
    assert m.map.find(node_id).note == text


def test_keyboard_navigation_directions_and_folded_nodes(project):
    pm = project[0]
    m = pm.mindmap
    tab = m.map.find(next(iter(m.links)))
    tab.side = 'right'
    upper = tab.add_child('Upper')
    lower = tab.add_child('Lower')
    left = m.map.root.add_child('Left', side='left')
    m.reconcile()
    payload = m.to_dict()
    activated, revealed = [], []
    m.tabActivated.connect(activated.append)
    m.revealNode.connect(revealed.append)
    m.select(m.map.root.id)
    m.navigate('left')
    assert m.selectedId == left.id
    m.navigate('right')
    assert m.selectedId == m.map.root.id
    m.navigate('right')
    assert m.selectedId == tab.id
    m.navigate('right')
    assert m.selectedId == upper.id
    m.navigate('down')
    assert m.selectedId == lower.id
    m.navigate('up')
    assert m.selectedId == upper.id
    m.navigate('left')
    assert m.selectedId == tab.id
    assert not activated and revealed[-1] == tab.id
    assert m.to_dict() == payload and not m.canUndo
    m.toggleFold()
    m.navigate('right')
    assert m.selectedId == tab.id
    # A selection hidden by a folded ancestor returns to that visible ancestor.
    m.select(lower.id)
    m.navigate('down')
    assert m.selectedId == tab.id
    m.navigate('invalid')
    assert m.selectedId == tab.id


def test_horizontal_navigation_stays_on_parent_child_links(project):
    m = project[0].mindmap
    root = m.map.root
    tab = m.map.find(next(iter(m.links)))
    tab.side = 'right'
    left = root.add_child('Left branch', side='left')
    left_first = left.add_child('Left first')
    left.add_child('Left second')
    right = root.add_child('Right branch', side='right')
    right_first = right.add_child('Right first')
    right.add_child('Right second')
    unrelated = root.add_child('Nearby branch', side='right')
    m.reconcile()
    before = m.to_dict()

    m.select(root.id)
    m.navigate('left')
    assert m.selectedId == left.id
    m.navigate('left')
    assert m.selectedId == left_first.id
    m.navigate('left')
    assert m.selectedId == left_first.id  # No jump to a nearby branch.
    m.navigate('right')
    assert m.selectedId == left.id
    m.navigate('right')
    assert m.selectedId == root.id
    m.navigate('right')
    assert m.selectedId == tab.id  # First right-side branch in tree order.
    m.select(right.id)
    m.navigate('right')
    assert m.selectedId == right_first.id
    m.navigate('right')
    assert m.selectedId == right_first.id
    m.navigate('left')
    assert m.selectedId == right.id
    m.navigate('left')
    assert m.selectedId == root.id
    assert m.to_dict() == before


def test_horizontal_navigation_shift_fold_scope_and_hidden_selection(project):
    m = project[0].mindmap
    tab_id = next(iter(m.links))
    tab = m.map.find(tab_id)
    tab.side = 'left'
    first = tab.add_child('First', side='left')
    second = tab.add_child('Second')
    grandchild = first.add_child('Grandchild')
    m.reconcile()
    m.set_scope(m.links[tab_id])
    before = m.to_dict()

    m.select(tab.id)
    m.navigate('right')
    assert m.selectedId == second.id  # Scoped root enters a branch, not its global parent.
    m.select(tab.id)
    m.toggleFold()
    m.navigate('right')
    assert m.selectedId == tab.id
    m.toggleFold()
    m.navigate('left')
    assert m.selectedId == first.id
    m.navigate('left', True)
    assert m.selectedId == grandchild.id and m.selectedIds == [first.id, grandchild.id]
    m.navigate('right', True)
    assert m.selectedId == first.id and set(m.selectedIds) == {first.id, grandchild.id}
    m.select(first.id)
    m.toggleFold()
    m.navigate('left')
    assert m.selectedId == first.id
    m.select(grandchild.id)
    m.navigate('right')
    assert m.selectedId == first.id  # Recover to the visible ancestor first.
    m.toggleFold()
    m.select(tab.id)
    m.navigate('left')
    assert m.selectedId == first.id
    m.select(second.id)
    m.navigate('right')
    assert m.selectedId == second.id
    assert m.to_dict() == before


def test_horizontal_navigation_skips_priority_filtered_branches(project):
    _, tabs, _, _ = project
    ids = priority_tasks(tabs, [0, 10])
    m = project[0].mindmap
    linked = {tab_id: m.map.find(node_id) for node_id, tab_id in m.links.items()}
    low, high = linked[ids[0]], linked[ids[1]]
    low.side = high.side = 'right'
    m.reconcile()
    m.setPriorityFilter(0)
    assert low not in m._layout() and high in m._layout()
    m.select(m.map.root.id)
    m.navigate('right')
    assert m.selectedId == high.id
    m.navigate('right')
    assert m.selectedId == high.id


def test_multi_cut_paste_preserves_branches_tab_links_and_history(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    root = m.map.root
    tab = m.map.find(next(iter(m.links)))
    parent = root.add_child('Branch')
    child = parent.add_child('Nested', note='Keep this note')
    target = root.add_child('Destination')
    target.folded = True
    m.reconcile()
    m.select(parent.id)
    m.select(child.id, 'toggle')
    m.select(tab.id, 'toggle')
    selected = set(m.selectedIds)
    before = m.to_dict()
    m.cutSelected()
    assert m.canPaste and set(m.cutNodeIds) == selected
    assert m.to_dict() == before  # Pending cut never removes unsaved content.
    m.select(target.id)
    m.pasteSelected()
    assert not m.canPaste
    assert [node.id for node in target.children] == [tab.id, parent.id]
    assert child.parent is parent and child.note == 'Keep this note'
    assert not target.folded and len(m.links) == tabs.tabCount
    assert set(m.selectedIds) == {tab.id, parent.id}
    after = m.to_dict()
    m.undo()
    assert m.to_dict() == before
    assert m.selectedIds == [target.id]
    m.redo()
    assert m.to_dict() == after
    assert set(m.selectedIds) == {tab.id, parent.id}


def test_multi_paste_rejects_cycles_without_partial_moves(project):
    m = project[0].mindmap
    a = m.map.root.add_child('A')
    descendant = a.add_child('Inside A')
    b = m.map.root.add_child('B')
    m.reconcile()
    m.select(b.id)
    m.select(a.id, 'toggle')
    m.cutSelected()
    before = m.to_dict()
    errors = []
    m.errorOccurred.connect(errors.append)
    for destination in (a, descendant):
        m.select(destination.id)
        m.pasteSelected()
        assert errors and m.to_dict() == before and m.canPaste
    m.cancelCut()
    assert not m.canPaste and not m.cutNodeIds
    m.select(m.map.root.id)
    assert not m.canCut
    m.cutSelected()
    assert not m.canPaste
    m.select(a.id, 'toggle')
    assert m.selectedIds == [a.id] and m.canCut


def test_clipboard_text_pastes_hierarchy_as_one_undoable_edit(project, app):
    m = project[0].mindmap
    target = m.map.root.add_child('Destination')
    target.folded = True
    other = m.map.root.add_child('Also selected')
    m.reconcile()
    m.select(other.id)
    m.select(target.id, 'add')
    before = m.to_dict()
    QGuiApplication.clipboard().setText('Parent\n  Child\n\nSibling')

    assert m.canPasteClipboardText
    assert m.pasteSelected()
    assert [node.text for node in target.children] == ['Parent', 'Sibling']
    assert [node.text for node in target.children[0].children] == ['Child']
    assert not target.folded
    assert m.selectedIds == [target.children[0].id, target.children[1].id]
    after = m.to_dict()

    m.undo()
    assert m.to_dict() == before
    assert m.selectedId == target.id and set(m.selectedIds) == {target.id, other.id}
    m.redo()
    assert m.to_dict() == after


def test_clipboard_opml_pastes_beneath_scoped_node_and_root_branches_go_right(project, app):
    m = project[0].mindmap
    tab_node_id, tab_id = next(iter(m.links.items()))
    tab_node = m.map.find(tab_node_id)
    m.set_scope(tab_id)
    m.select(tab_node.id)
    QGuiApplication.clipboard().setText(
        '<?xml version="1.0"?><opml><body>'
        '<outline text="One"><outline title="Child"/></outline>'
        '<outline text="Two"/>'
        '</body></opml>'
    )

    assert m.pasteSelected()
    one, two = tab_node.children[-2:]
    assert (one.text, two.text) == ('One', 'Two')
    assert [node.text for node in one.children] == ['Child']
    assert one.side == 'right' and two.side == 'right'


def test_clipboard_malformed_opml_is_rejected_without_history(project, app):
    m = project[0].mindmap
    before = m.to_dict()
    history = len(m._undo)
    errors = []
    m.errorOccurred.connect(errors.append)
    QGuiApplication.clipboard().setText("<opml><body><outline text='Broken'></body>")

    assert not m.canPasteClipboardText
    assert not m.pasteSelected()
    assert m.to_dict() == before and len(m._undo) == history
    assert errors == ['Clipboard contains malformed or empty OPML.']


def test_pending_cut_takes_precedence_over_clipboard_text(project, app):
    m = project[0].mindmap
    branch = m.map.root.add_child('Move me')
    target = m.map.root.add_child('Destination')
    m.reconcile()
    m.select(branch.id)
    m.cutSelected()
    QGuiApplication.clipboard().setText('Do not import')
    m.select(target.id)

    assert m.canPaste and m.canPasteClipboardText
    assert m.pasteSelected()
    assert branch.parent is target
    assert all(node.text != 'Do not import' for node in m.map.walk())
    assert not m.canPaste


def test_pending_cut_tracks_tab_changes_and_clears_on_scrub(project):
    pm, tabs, _, _ = project
    tabs.addTab('Delete this tab')
    m = pm.mindmap
    node_id = next(key for key, value in m.links.items() if value == tabs.getAllTabs()[1].id)
    m.select(node_id)
    m.cutSelected()
    tabs.renameTab(1, 'Renamed')
    assert m.map.find(node_id).text == 'Renamed'
    tabs.removeTab(1)
    assert node_id not in m.links and m.canPaste
    m.select(m.map.root.id)
    m.pasteSelected()
    assert m.map.find(node_id).text == 'Renamed'
    m.cutSelected()
    pm.scrubProjectData()
    assert not m.canPaste and not m.cutNodeIds
    assert m.selectedIds == [m.map.root.id]
    assert 'Renamed' not in str(m.to_dict())


def test_multiselection_toggle_range_and_keyboard_extension(project):
    m = project[0].mindmap
    a = m.map.root.add_child('A', side='right')
    hidden = a.add_child('Hidden')
    a.folded = True
    b = m.map.root.add_child('B', side='right')
    c = m.map.root.add_child('C', side='right')
    m.reconcile()
    m.select(a.id)
    m.select(c.id, 'range')
    assert m.selectedIds == [a.id, b.id, c.id]
    assert hidden.id not in m.selectedIds
    m.select(b.id, 'toggle')
    assert set(m.selectedIds) == {a.id, c.id}
    m.select(c.id, 'toggle')
    m.select(a.id, 'toggle')
    assert not m.selectedIds and not m.canCut
    m.select(a.id)
    before = m.to_dict()
    m.navigate('down', True)
    assert set(m.selectedIds) == {a.id, b.id}
    assert m.to_dict() == before


def test_multi_delete_is_atomic_and_undo_restores_selection(project):
    m = project[0].mindmap
    a = m.map.root.add_child('A')
    child = a.add_child('Child')
    b = m.map.root.add_child('B')
    m.reconcile()
    m.select(a.id)
    m.select(child.id, 'toggle')
    m.select(b.id, 'toggle')
    before = m.to_dict()
    selected = m.selectedIds
    m.deleteSelected()
    assert m.map.find(a.id) is None and m.map.find(b.id) is None
    m.undo()
    assert m.to_dict() == before and m.selectedIds == selected
    m.select(next(iter(m.links)), 'toggle')
    selected = m.selectedIds
    m.deleteSelected()
    assert project[1].tabCount == 0
    assert not m.map.root.children
    m.undo()
    assert m.to_dict() == before and m.selectedIds == selected


def test_qml_multi_selection_cut_and_paste(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    tab_id = next(iter(m.links))
    m.map.find(tab_id).side = 'left'
    a, b, c = [m.map.root.add_child(label, side='right') for label in ('A', 'B', 'C')]
    m.reconcile()
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(message.toString() for message in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def item_for(node_id):
        def find(item):
            if item.objectName() == 'mindmapNode_' + node_id:
                return item
            for child in item.childItems():
                found = find(child)
                if found is not None:
                    return found
            return None
        return find(window.contentItem())

    def click(node_id, modifier=Qt.NoModifier):
        item = item_for(node_id)
        QTest.mouseClick(window, Qt.LeftButton, modifier,
                         item.mapToScene(item.boundingRect().center()).toPoint())

    try:
        click(a.id, Qt.ControlModifier)
        click(b.id, Qt.ControlModifier)
        assert set(m.selectedIds) == {a.id, b.id}
        click(c.id, Qt.ShiftModifier)
        assert set(m.selectedIds) == {b.id, c.id}
        click(a.id, Qt.ControlModifier)
        assert all(item_for(node.id).property('selected') for node in (a, b, c))
        QTest.keyClick(key_target(window), Qt.Key_X, Qt.ControlModifier)
        assert m.canPaste and item_for(a.id).opacity() < 1
        click(tab_id)
        assert pm.mindmapVisible and m.selectedId == tab_id
        QTest.keyClick(key_target(window), Qt.Key_V, Qt.ControlModifier)
        assert not m.canPaste
        assert [node.id for node in m.map.find(tab_id).children] == [a.id, b.id, c.id]
        QTest.keyClick(key_target(window), Qt.Key_Z, Qt.ControlModifier)
        assert all(m.map.find(node.id).parent is m.map.root for node in (a, b, c))
        QTest.keyClick(key_target(window), Qt.Key_Y, Qt.ControlModifier)
        assert all(m.map.find(node.id).parent.id == tab_id for node in (a, b, c))
        QTest.keyClick(key_target(window), Qt.Key_X, Qt.ControlModifier)
        QTest.keyClick(key_target(window), Qt.Key_Escape)
        assert not m.canPaste
        assert not warnings, warnings
    finally:
        pm.scrubProjectData()
        QTest.qWait(30)
        window.close()


def test_qml_ctrl_c_then_ctrl_v_copies_selected_branch(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    source = m.map.root.add_child('Copied branch')
    source.add_child('Copied child')
    destination = m.map.root.add_child('Destination')
    m.select(source.id)
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    try:
        pane = window.findChild(QObject, 'mindmapPane')
        assert pane is not None
        pane.forceActiveFocus()

        QTest.keyClick(key_target(window), Qt.Key_C, Qt.ControlModifier)
        QTest.qWait(30)
        assert QGuiApplication.clipboard().text() == (
            'Copied branch\n  Copied child'
        )

        m.select(destination.id)
        QTest.keyClick(key_target(window), Qt.Key_V, Qt.ControlModifier)
        QTest.qWait(30)
        pasted = destination.children[-1]
        assert pasted.text == 'Copied branch'
        assert [node.text for node in pasted.children] == ['Copied child']
    finally:
        pm.scrubProjectData()
        QTest.qWait(30)
        window.close()


def test_qml_ctrl_v_imports_clipboard_text_and_updates_paste_actions(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    clipboard = QGuiApplication.clipboard()
    clipboard.clear()
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    try:
        pane = window.findChild(QObject, 'mindmapPane')
        toolbar_paste = window.findChild(QObject, 'mindmapToolbarPaste')
        context_paste = window.findChild(QObject, 'mindmapContextPaste')
        assert pane is not None and toolbar_paste is not None and context_paste is not None
        assert not toolbar_paste.property('enabled') and not context_paste.property('enabled')

        clipboard.setText('Clipboard parent\n  Clipboard child')
        QTest.qWait(30)
        assert m.canPasteClipboardText
        assert toolbar_paste.property('enabled') and context_paste.property('enabled')

        pane.forceActiveFocus()
        QTest.keyClick(key_target(window), Qt.Key_V, Qt.ControlModifier)
        QTest.qWait(30)
        parent = next(node for node in m.map.root.children if node.text == 'Clipboard parent')
        assert [node.text for node in parent.children] == ['Clipboard child']

        clipboard.clear()
        QTest.qWait(30)
        assert not m.canPasteClipboardText
        assert not toolbar_paste.property('enabled') and not context_paste.property('enabled')
    finally:
        pm.scrubProjectData()
        QTest.qWait(30)
        window.close()


def test_tab_scope_shared_edits_and_boundaries(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    tab_root = next(iter(m.links))
    m.select(tab_root)
    child = thought(m, 'Child')
    descendant = thought(m, 'Descendant')
    m.select(m.map.root.id)
    outside = thought(m, 'Outside')
    pm.switchTab(0)
    assert pm.mindmapVisible and m.view_root.id == tab_root
    assert {n['id'] for n in m.nodes} == {tab_root, child, descendant}
    m.select(outside)
    assert m.selectedId == tab_root
    before = m.to_dict()
    m.moveNode(tab_root, child, 'child')
    m.moveNode(child, outside, 'child')
    m.deleteSelected()
    m.cutSelected()
    m.activate(tab_root)
    assert m.to_dict() == before and not m.canPaste and not pm.canGoBack
    m.addThought(True)  # A sibling of the view root becomes its child.
    added = m.selectedId
    assert m.map.find(added).parent.id == tab_root
    m.editSelected('Local edit', 'Local note')
    m.setSide('left')
    decoded, _ = m.decode(m.to_dict())
    assert decoded.find(added).side == 'left'
    m.toggleCompleted()
    pm.showMindmap()
    assert m.map.find(added).text == 'Local edit'
    m.select(added)
    assert m.selectedNode['completed']
    m.undo()
    assert not m.selectedNode['completed']
    m.redo()
    m.editSelected('Global edit', 'Updated note')
    pm.showTabMindmap()
    m.select(added)
    assert m.selectedNode['text'] == 'Global edit'
    assert m.selectedNode['note'] == 'Updated note'
    assert m.selectedNode['completed']
    m.deleteSelected()
    assert added not in m.to_dict()['completed']
    m.undo()
    assert added in m.to_dict()['completed']
    tabs.renameTab(0, 'Renamed')
    assert m.view_root.text == 'Renamed'


def test_tab_views_nested_navigation_and_canvas(project):
    pm, tabs, _, diagram = project
    item_id = diagram.addBox(10, 20)
    m = pm.mindmap
    first = next(iter(m.links))
    tabs.addTab('Nested')
    second = next(k for k, v in m.links.items() if v == tabs.getAllTabs()[1].id)
    m.moveNode(second, first, 'child')
    m.select(second)
    child = thought(m)
    pm.showMindmap()
    m.activate(first)
    assert m.view_root.id == first
    m.activate(second)
    assert m.view_root.id == second and pm.mindmapVisible
    pm.goBack()
    assert m.view_root.id == first and pm.mindmapVisible
    pm.goBack()
    assert not m.tabScoped and pm.mindmapVisible
    pm.switchTab(0)
    pm.showTabCanvas()
    assert not pm.mindmapVisible
    assert any(item['id'] == item_id for item in diagram.to_dict()['items'])
    pm.showTabMindmap()
    assert m.view_root.id == first
    pm.switchTab(1)
    m.select(child)
    m.deleteSelected()
    assert pm.mindmapVisible and m.view_root.id == second
    pm.switchTab(0)
    pm.switchTab(1)
    assert pm.mindmapVisible and m.tabScoped
    pm.showTabMindmap()
    assert {n['id'] for n in m.nodes} == {second}
    pm.removeTab(1)
    assert m.view_root.id == first
    assert m.map.find(second) is not None and second not in m.links


def test_completion_selection_legacy_and_validation(project):
    m = project[0].mindmap
    parent = thought(m)
    child = thought(m)
    m.select(parent)
    m.toggleCompleted()
    assert m.to_dict()['completed'] == [parent]
    m.select(child, 'add')
    m.toggleCompleted()
    assert set(m.to_dict()['completed']) == {parent, child}
    m.toggleCompleted()
    assert not m.to_dict()['completed']
    m.undo()
    assert set(m.to_dict()['completed']) == {parent, child}
    payload = m.to_dict()
    m.load(payload)
    assert m.to_dict() == payload
    for invalid in (None, {}, ['missing'], [parent, parent], [1], [[]]):
        with pytest.raises(ValueError, match='completion'):
            m.decode(dict(payload, completed=invalid))
    del payload['completed']
    m.load(payload)
    assert not any(n['completed'] for n in m.nodes)


def test_measure_progress_counts_direct_children_and_tracks_edits(project):
    m = project[0].mindmap
    parent = m.map.root.add_child('Measured parent')
    first = parent.add_child('First')
    second = parent.add_child('Second')
    grandchild = first.add_child('Grandchild')
    outside = m.map.root.add_child('Outside')
    m.reconcile()

    def progress():
        return next(node for node in m.nodes if node['id'] == parent.id)['progressPercent']

    m.toggleMeasureProgress(parent.id)
    assert m.measuresProgress(parent.id) and progress() == 0
    m.select(parent.id)
    m.toggleCompleted()
    assert progress() == 0  # The measuring node does not count itself.
    m.select(grandchild.id)
    m.toggleCompleted()
    assert progress() == 0  # Grandchildren do not count.
    m.select(first.id)
    m.toggleCompleted()
    assert progress() == 50
    m.map.find(parent.id).folded = True
    m.reconcile()
    assert progress() == 50
    m.select(second.id)
    m.toggleCompleted()
    assert progress() == 100
    m.moveNode(outside.id, parent.id, 'child')
    assert progress() == 67
    m.undo()
    assert progress() == 100
    m.redo()
    assert progress() == 67
    m.select(outside.id)
    m.deleteSelected()
    assert progress() == 100
    m.select(second.id)
    m.deleteSelected()
    assert progress() == 100
    m.select(first.id)
    m.deleteSelected()
    assert progress() == 0
    m.undo()
    assert progress() == 100
    m.select(parent.id)
    m.deleteSelected()
    assert not m.measuresProgress(parent.id)
    assert parent.id not in m.to_dict()['measure_progress']
    m.undo()
    assert m.measuresProgress(parent.id) and progress() == 100


def test_measure_progress_persists_validates_and_follows_history(project):
    m = project[0].mindmap
    tab = next(iter(m.links))
    m.toggleMeasureProgress(tab)
    assert m.selectedNode['measureProgress'] is False
    m.select(tab)
    assert m.selectedNode['measureProgress'] is True
    assert next(node for node in m.nodes if node['id'] == tab)['progressPercent'] == 0
    payload = m.to_dict()
    assert payload['measure_progress'] == [tab]
    m.undo()
    assert not m.measuresProgress(tab)
    m.redo()
    assert m.measuresProgress(tab)
    restored = MindMapController()
    restored.load(payload)
    assert restored.measuresProgress(tab)
    old_payload = dict(payload)
    old_payload.pop('measure_progress')
    restored.load(old_payload)
    assert not restored.measuresProgress(tab)
    for invalid in (None, {}, 'node', [42], ['missing'], [tab, tab]):
        with pytest.raises(ValueError, match='progress settings'):
            m.decode(dict(payload, measure_progress=invalid))
    m.toggleMeasureProgress(tab)
    assert not m.measuresProgress(tab)
    m.undo()
    assert m.measuresProgress(tab)


def test_qml_measure_progress_menu_and_badge(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    tab = next(iter(m.links))
    m.select(tab)
    child = thought(m, 'Progress child')
    m.select(tab)
    m.editSelected(m.map.find(tab).text, 'Progress planning note')
    m.toggleBookmark(tab)
    assert pm.setMindmapReminder(tab, reminder_date(), False)
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(x.toString() for x in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def find_item(item, name):
        if item.objectName() == name:
            return item
        for nested in item.childItems():
            found = find_item(nested, name)
            if found is not None:
                return found

    def click(item):
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         item.mapToScene(item.boundingRect().center()).toPoint())
        QTest.qWait(30)

    try:
        badge = find_item(window.contentItem(), 'mindmapProgressBadge_' + tab)
        assert not badge.isVisible()
        click(window.findChild(QObject, 'mindmapActionsButton'))
        action = window.findChild(QObject, 'mindmapMeasureProgress')
        assert action.property('text') == 'Measure progress'
        click(action)
        badge = find_item(window.contentItem(), 'mindmapProgressBadge_' + tab)
        label = find_item(badge, 'mindmapProgressText_' + tab)
        assert badge.isVisible() and label.property('text') == 'Progress: 0%'
        node = find_item(window.contentItem(), 'mindmapNode_' + tab)
        title = find_item(node, 'mindmapNodeText_' + tab)
        note_icon = find_item(node, 'mindmapNoteIcon_' + tab)
        bookmark_icon = find_item(node, 'mindmapBookmarkIcon_' + tab)
        assert note_icon.isVisible() and note_icon.property('text') == '\U0001f4dd'
        assert bookmark_icon.isVisible()
        assert note_icon.x() + note_icon.width() <= bookmark_icon.x()
        assert bookmark_icon.x() + bookmark_icon.width() <= title.x()
        assert title.y() + title.height() <= badge.y()
        reminder = find_item(node, 'mindmapReminderBadge_' + tab)
        assert reminder.isVisible() and badge.y() + badge.height() <= reminder.y()
        priority = find_item(node, 'mindmapPriorityRank_' + tab)
        if priority.isVisible():
            assert priority.y() + priority.height() <= badge.y()
        m.select(child)
        m.toggleCompleted()
        QTest.qWait(30)
        assert find_item(window.contentItem(), 'mindmapProgressText_' + tab).property('text') == 'Progress: 100%'
        assert not find_item(window.contentItem(), 'mindmapProgressBadge_' + child).isVisible()
        menu = window.findChild(QObject, 'mindmapNodeMenu')
        menu.setProperty('targetNodeId', tab)
        context_action = window.findChild(QObject, 'mindmapMeasureProgressMenuItem')
        assert context_action.property('text') == 'Stop measuring progress'
        QMetaObject.invokeMethod(context_action, 'triggered')
        assert not m.measuresProgress(tab)
        assert not find_item(window.contentItem(), 'mindmapProgressBadge_' + tab).isVisible()

        m.select(tab)
        m.editSelected(m.map.find(tab).text, '  ')
        QTest.qWait(30)
        assert not find_item(window.contentItem(), 'mindmapNoteIcon_' + tab).isVisible()
        m.editSelected(m.map.find(tab).text, 'Progress planning note')
        QTest.qWait(30)
        note_icon = find_item(window.contentItem(), 'mindmapNoteIcon_' + tab)
        assert note_icon.isVisible()
        click(note_icon)
        editor = native_editor(window)
        assert editor.property('visible') and m.selectedId == tab
        assert native_editor(window).title.text() == m.map.find(tab).text
        QTest.keyClick(key_target(window), Qt.Key_Escape)
        assert not warnings, warnings
    finally:
        window.close()


def test_qml_tab_switch_completion_and_editor_focus(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    root_id = next(iter(m.links))
    m.select(root_id)
    child = thought(m)
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(x.toString() for x in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.switchTab(0)
    QTest.qWait(100)
    pane = window.findChild(QObject, 'mindmapPane')
    m.select(child)
    pane.forceActiveFocus()
    QTest.keyClick(key_target(window), Qt.Key_F4)
    assert m.selectedNode['completed']
    QMetaObject.invokeMethod(window.findChild(QObject, 'mindmapActionsMenu'), 'open')
    QTest.qWait(30)
    button = window.findChild(QObject, 'mindmapComplete')
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     button.mapToScene(button.boundingRect().center()).toPoint())
    assert not m.selectedNode['completed']
    QTest.keyClick(key_target(window), Qt.Key_F2)
    QTest.keyClick(key_target(window), Qt.Key_F4)
    assert not m.selectedNode['completed']
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    canvas = window.findChild(QObject, 'tabMindmapCanvas')
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     canvas.mapToScene(canvas.boundingRect().center()).toPoint())
    assert not pm.mindmapVisible
    switch = window.findChild(QObject, 'tabMindmapSwitch')
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     switch.mapToScene(switch.boundingRect().center()).toPoint())
    assert pm.mindmapVisible and m.view_root.id == root_id
    assert not warnings
    window.close()


def reminder_date(minutes=60):
    from datetime import datetime, timedelta
    return (datetime.now() + timedelta(minutes=minutes)).strftime('%Y-%m-%d %H:%M')


@pytest.mark.parametrize('node_kind', ['root', 'tab', 'thought'])
def test_node_reminder_crud_and_completion(project, node_kind):
    pm, _, tasks, _ = project
    m = pm.mindmap
    node_id = (m.map.root.id if node_kind == 'root' else
               next(iter(m.links)) if node_kind == 'tab' else thought(m))
    date = reminder_date()
    assert pm.setMindmapReminder(node_id, date, True)
    m.select(node_id)
    assert m.selectedNode['reminderAt'] == date
    assert m.selectedNode['reminderSendNotification']
    entries = pm.getActiveReminders()
    assert [(entry['kind'], entry['nodeId']) for entry in entries] == [('mindmap', node_id)]
    assert entries[0]['sendNotification']
    assert tasks.to_dict()['tasks'] == []
    assert not pm.setMindmapReminder(node_id, 'invalid', False)
    assert not pm.setMindmapReminder('missing-node', date, False)
    assert m.reminderData(node_id)['reminderAt'] == date
    updated = reminder_date(120)
    assert pm.setMindmapReminder(node_id, updated, False)
    assert m.reminderData(node_id)['reminderAt'] == updated
    m.toggleCompleted()
    assert not m.reminders and not pm.getActiveReminders()
    m.undo()
    assert m.reminderData(node_id)['reminderAt'] == updated
    m.redo()
    assert not m.reminders
    m.undo()
    pm.clearMindmapReminder(node_id)
    assert not m.reminders
    m.undo()
    assert m.reminderData(node_id)['reminderAt'] == updated


def test_node_reminders_persist_and_older_projects_load(project, tmp_path, monkeypatch):
    pm, _, _, _ = project
    m = pm.mindmap
    node_id = thought(m)
    date = reminder_date()
    assert pm.setMindmapReminder(node_id, date, True)
    credentials = EncryptionCredentials(passphrase='node-reminder-test')
    monkeypatch.setattr(pm, '_prompt_encryption_credentials', lambda *a: credentials)
    path = tmp_path / 'reminders.progress'
    assert pm.saveProject(str(path))
    pm.clearMindmapReminder(node_id)
    pm.loadProject(str(path))
    assert m.reminderData(node_id)['reminderAt'] == date
    assert m.reminderData(node_id)['reminderSendNotification']
    old_payload = m.to_dict()
    old_payload.pop('reminders')
    m.load(old_payload)
    assert not m.reminders


@pytest.mark.parametrize('value', [None, [], {'at': 'tomorrow', 'send_notification': False},
                                  {'at': float('nan'), 'send_notification': False},
                                  {'at': float('inf'), 'send_notification': False},
                                  {'at': 10**20, 'send_notification': False},
                                  {'at': 10**1000, 'send_notification': False},
                                  {'at': 123, 'send_notification': 'yes'}])
def test_node_reminder_payload_validation(project, value):
    m = project[0].mindmap
    payload = m.to_dict()
    payload['reminders'] = {m.map.root.id: value}
    with pytest.raises(ValueError, match='reminder'):
        m.decode(payload)
    payload['reminders'] = {'missing': {'at': 123, 'send_notification': False}}
    with pytest.raises(ValueError, match='reminder'):
        m.decode(payload)


def test_node_reminders_survive_move_conversion_and_delete_undo(project):
    pm, _, _, _ = project
    m = pm.mindmap
    parent = thought(m, 'Parent')
    child = thought(m, 'Child')
    assert pm.setMindmapReminder(child, reminder_date(), True)
    expected = copy.deepcopy(m.reminders)
    m.editSelected('Renamed', '')
    m.moveNode(child, m.map.root.id, 'child')
    assert m.reminders == expected
    m.select(child)
    m.createTabFromSelected()
    assert child in m.links and m.reminders == expected
    m.deleteSelected()
    assert child not in m.reminders
    m.undo()
    assert m.reminders == expected
    m.redo()
    assert child not in m.reminders
    assert m.map.find(parent) is not None


@pytest.mark.parametrize('send_notification', [False, True])
def test_node_reminder_due_once_across_history_and_renewal(project, monkeypatch, send_notification):
    pm, _, _, _ = project
    m = pm.mindmap
    node_id = thought(m, 'Call someone')
    due, published, saved = [], [], []
    pm.mindmapReminderDue.connect(lambda *args: due.append(args))
    monkeypatch.setattr(pm, '_publishReminderNotification', lambda *args, **kwargs: published.append((args, kwargs)))
    monkeypatch.setattr(pm, '_save_after_reminder', lambda: saved.append(True))
    assert pm.setMindmapReminder(node_id, reminder_date(-1), send_notification)
    m.editSelected('Current title', '')
    m.editSelected('Another title', '')
    m.undo()  # Both history stacks contain the schedule at delivery.
    pm.showTabCanvas()
    pm._processReminderTimers()
    assert due == [(node_id, 'Current title', send_notification)]
    assert len(published) == int(send_notification)
    if published:
        assert published[0] == ((0, 'Current title'), {'scope_label': 'Mindmap'})
    assert saved == [True]
    assert not m.reminders
    m.redo()
    pm._processReminderTimers()
    while m.canUndo:
        m.undo()
        pm._processReminderTimers()
    while m.canRedo:
        m.redo()
        pm._processReminderTimers()
    assert len(due) == 1
    assert pm.setMindmapReminder(node_id, reminder_date(60), send_notification)
    assert len(pm.getActiveReminders()) == 1


def test_open_node_reminder_unfolds_and_leaves_unrelated_scope(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    branch = thought(m, 'Branch')
    node_id = thought(m, 'Deep node')
    m.map.find(branch).folded = True
    m.map.root.folded = True
    m.set_scope(tabs.getAllTabs()[0].id)
    pm.showTabCanvas()
    pm.openMindmapReminder(node_id)
    assert pm.mindmapVisible and not m.tabScoped
    assert m.selectedId == node_id
    assert node_id in {node['id'] for node in m.nodes}
    assert not m.map.find(branch).folded and not m.map.root.folded


def test_qml_node_reminder_controls_and_overview(project, app, tmp_path, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    node_id = thought(m, 'Remember this thought')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(message.toString() for message in messages))
    window = engine.rootObjects()[0]
    window.setWidth(1280)
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find(child, name)
            if found is not None:
                return found

    def click(item):
        point = item.mapToScene(item.boundingRect().center()).toPoint()
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point)
        QTest.qWait(40)

    try:
        overview = find(window.contentItem(), 'reminderOverview')
        assert overview.isVisible()
        overview.setProperty('selectedDate', '')
        m.select(node_id, 'only')
        QTest.qWait(40)
        click(window.findChild(QObject, 'mindmapActionsButton'))
        button = window.findChild(QObject, 'mindmapReminder')
        click(button)
        dialog = window.findChild(QObject, 'reminderDialog')
        assert dialog.property('visible') and dialog.property('nodeId') == node_id
        date, clock = reminder_date().split(' ')
        dialog.setProperty('dateValue', date)
        dialog.setProperty('timeValue', clock)
        QMetaObject.invokeMethod(dialog, 'accept')
        QTest.qWait(80)
        assert m.reminderData(node_id)['reminderAt'] == date + ' ' + clock
        QMetaObject.invokeMethod(window.findChild(QObject, 'mindmapPane'), 'fitMap')
        QTest.qWait(80)
        badge = find(window.contentItem(), 'mindmapReminderBadge_' + node_id)
        assert badge.isVisible()
        click(badge)
        menu = window.findChild(QObject, 'mindmapNodeMenu')
        assert menu.property('visible')
        update = window.findChild(QObject, 'mindmapSetReminder')
        assert update.property('text') == 'Update Reminder'
        QMetaObject.invokeMethod(menu, 'close')
        QTest.qWait(30)
        pm.showTabCanvas()
        QTest.qWait(40)
        assert overview.isVisible()
        click(find(window.contentItem(), 'openPlanningMonth'))
        click(find(window.contentItem(), 'reminderActions_' + node_id))
        click(find(window.contentItem(), 'openReminder_' + node_id))
        assert pm.mindmapVisible and m.selectedId == node_id
        click(find(window.contentItem(), 'openPlanningMonth'))
        click(find(window.contentItem(), 'reminderActions_' + node_id))
        click(find(window.contentItem(), 'editReminder_' + node_id))
        assert dialog.property('nodeId') == node_id
        assert dialog.property('dateValue') == date
        QMetaObject.invokeMethod(dialog, 'reject')
        QTest.qWait(40)
        click(find(window.contentItem(), 'closePlanningMonth'))
        # Narrow layouts and multiple zoom factors keep the badge inside its node.
        pane = window.findChild(QObject, 'mindmapPane')
        for width, zoom in [(800, 0.7), (800, 1.4), (1280, 1.0)]:
            window.setWidth(width)
            window.setHeight(800)
            QMetaObject.invokeMethod(pane, 'fitMap')
            pane.setProperty('zoom', zoom)
            pm.openMindmapReminder(node_id)
            QTest.qWait(80)
            badge = find(window.contentItem(), 'mindmapReminderBadge_' + node_id)
            node = find(window.contentItem(), 'mindmapNode_' + node_id)
            assert badge.x() >= 0 and badge.x() + badge.width() <= node.width()
            assert badge.y() >= 36 and badge.y() + badge.height() <= node.height()
            # The calendar stacks above the reminder list in narrow windows.
            # Keep the panel separate from the map and leave room for its node.
            overview_bottom = overview.mapToScene(overview.boundingRect().bottomLeft()).y()
            pane_top = pane.mapToScene(pane.boundingRect().topLeft()).y()
            assert overview_bottom <= pane_top
            viewport = window.findChild(QObject, 'mindmapViewport')
            assert viewport.isVisible()
            assert viewport.height() >= node.height() * zoom
            viewport_bottom = viewport.mapToScene(viewport.boundingRect().bottomLeft()).y()
            assert viewport_bottom <= window.height()
            window.grabWindow().save(str(tmp_path / f"mindmap-reminders-{width}-{zoom}.png"))
        window.grabWindow().save(str(tmp_path / 'mindmap-reminders.png'))
        click(find(window.contentItem(), 'openPlanningMonth'))
        click(find(window.contentItem(), 'reminderActions_' + node_id))
        click(find(window.contentItem(), 'clearReminder_' + node_id))
        assert not m.reminders
        click(find(window.contentItem(), 'closePlanningMonth'))
        m.select(next(iter(m.links)), 'toggle')
        QTest.qWait(30)
        assert not button.isEnabled()
        assert not warnings
    finally:
        window.close()


def test_qml_node_quick_reminder_offsets_and_notification_preservation(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    node_id = thought(m, 'Quick reminder thought')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(message.toString() for message in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find(child, name)
            if found is not None:
                return found

    try:
        node = find(window.contentItem(), 'mindmapNode_' + node_id)
        point = node.mapToScene(node.boundingRect().center()).toPoint()
        QTest.mouseClick(window, Qt.RightButton, Qt.NoModifier, point)
        QTest.qWait(30)

        menu = window.findChild(QObject, 'mindmapNodeMenu')
        quick_menu = window.findChild(QObject, 'mindmapQuickReminderMenu')
        assert menu.property('targetNodeId') == node_id
        assert quick_menu.property('title') == 'Quick reminder'

        actions = [
            ('mindmapQuickReminder10Minutes', '10 minutes', 10),
            ('mindmapQuickReminder20Minutes', '20 minutes', 20),
            ('mindmapQuickReminder1Hour', '1 hour', 60),
            ('mindmapQuickReminder24Hours', '24 hours', 24 * 60),
            ('mindmapQuickReminder2Days', '2 days', 2 * 24 * 60),
            ('mindmapQuickReminder7Days', '7 days', 7 * 24 * 60),
        ]
        for index, (object_name, label, minutes) in enumerate(actions):
            action = window.findChild(QObject, object_name)
            assert action.property('text') == label
            if index == 1:
                assert pm.setMindmapReminder(node_id, reminder_date(), True)
            before = time.time()
            QMetaObject.invokeMethod(action, 'triggered')
            QTest.qWait(40)
            seconds_until_due = m.reminders[node_id]['at'] - before
            assert minutes * 60 - 61 <= seconds_until_due <= minutes * 60 + 5
            assert m.reminderData(node_id)['reminderSendNotification'] is (index >= 1)

        badge = find(window.contentItem(), 'mindmapReminderBadge_' + node_id)
        assert badge.isVisible()
        reminders = pm.getActiveReminders()
        assert len(reminders) == 1 and reminders[0]['nodeId'] == node_id
        assert not warnings
    finally:
        window.close()


def test_qml_due_reminder_renewal_keeps_target_with_queued_alerts(project, app, monkeypatch, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    first = thought(m, 'First reminder')
    second = thought(m, 'Second reminder')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(message.toString() for message in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(100)
    monkeypatch.setattr(pm, '_save_after_reminder', lambda: None)
    try:
        pm.setMindmapReminder(first, reminder_date(-1), False)
        pm.setMindmapReminder(second, reminder_date(-1), False)
        pm._processReminderTimers()
        QTest.qWait(50)
        popup = window.findChild(QObject, 'reminderDuePopup')
        assert popup.property('visible')
        assert window.property('pendingReminderNodeId') == first
        renew = window.findChild(QObject, 'renewDueReminder')
        QMetaObject.invokeMethod(renew, 'clicked')
        QTest.qWait(50)
        dialog = window.findChild(QObject, 'reminderDialog')
        assert dialog.property('visible') and dialog.property('nodeId') == first
        assert not popup.property('visible')
        date, clock = reminder_date(120).split(' ')
        dialog.setProperty('dateValue', date)
        dialog.setProperty('timeValue', clock)
        QMetaObject.invokeMethod(dialog, 'accept')
        QTest.qWait(50)
        assert m.reminderData(first)['reminderAt'] == date + ' ' + clock
        assert second not in m.reminders
        assert popup.property('visible')
        assert window.property('pendingReminderNodeId') == second
        QMetaObject.invokeMethod(popup, 'close')
        QTest.qWait(30)
        assert not warnings
    finally:
        window.close()


@pytest.mark.parametrize('side', ['left', 'right'])
def test_add_thought_at_gap_history_and_sides(app, side):
    from actiondraw._vendor.pyplane.layout import assigned_sides
    m = MindMapController()
    a = m.map.root.add_child('A', side=side)
    other = m.map.root.add_child('Other', side='right' if side == 'left' else 'left')
    b = m.map.root.add_child('B', side=side)
    m.map.root.add_child('Automatic')
    m.select(other.id)
    before = m.to_dict()
    before_sides = {n.id: s for n, s in assigned_sides(m.map).items()}
    boxes = m._layout()
    x = boxes[a].x + boxes[a].width / 2
    y = (boxes[a].y + boxes[a].height + boxes[b].y) / 2
    assert m.addThoughtAt(x, y)
    created = m.map.find(m.selectedId)
    assert m.map.root.children == [a, other, created, b, m.map.root.children[-1]]
    assert created.side == side
    assert all(assigned_sides(m.map)[m.map.find(key)] == value for key, value in before_sides.items())
    assert len(m._undo) == 1
    after = m.to_dict()
    m.undo()
    assert m.to_dict() == before and m.selectedId == other.id
    m.redo()
    assert m.to_dict() == after and m.selectedIds == [created.id]
    m.load(after)
    assert m.to_dict() == after


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('placement', ['above', 'below', 'child', 'folded'])
def test_add_thought_at_nearest(app, side, placement):
    m = MindMapController()
    parent = m.map.root.add_child('Parent', side=side)
    a, b = [parent.add_child(t) for t in ('A', 'B')]
    if placement == 'folded':
        parent.folded = True
        target = parent
    else:
        target = a if placement == 'above' else b
    box = m._layout()[target]
    if placement in ('child', 'folded'):
        x = box.x - 30 if side == 'left' else box.x + box.width + 30
        y = box.center_y
    else:
        x = box.x + box.width / 2
        y = box.y - 15 if placement == 'above' else box.y + box.height + 15
    assert m.addThoughtAt(x, y)
    node = m.map.find(m.selectedId)
    assert node.parent is (target if placement in ('child', 'folded') else parent)
    assert not node.parent.folded
    if placement == 'above':
        assert parent.children == [node, a, b]
    elif placement == 'below':
        assert parent.children == [a, b, node]
    elif placement == 'folded':
        assert parent.children == [a, b, node]


@pytest.mark.parametrize('x,side', [(-10000, 'left'), (10000, 'right')])
def test_add_thought_at_root_and_invalid_points(app, x, side):
    m = MindMapController()
    before = m.to_dict()
    assert not m.addThoughtAt(0, 0)
    assert not m.addThoughtAt(float('nan'), 0)
    assert not m.addThoughtAt(0, float('inf'))
    assert m.to_dict() == before and not m.canUndo
    assert m.addThoughtAt(x, 0)
    node = m.map.find(m.selectedId)
    assert node.parent is m.map.root and node.side == side


def test_add_thought_at_scope_and_tie(project):
    m = project[0].mindmap
    tab = m.map.find(next(iter(m.links)))
    outside = m.map.root.add_child('Outside')
    m.set_scope(m.links[tab.id])
    a, b = [tab.add_child(t, side='right') for t in ('A', 'B')]
    boxes = m._layout()
    # Just beyond both outer edges: equal distance chooses A in visible order.
    assert m.addThoughtAt(boxes[a].x + boxes[a].width + 20,
                          (boxes[a].y + boxes[a].height + boxes[b].y) / 2)
    assert m.map.find(m.selectedId).parent is a
    assert outside.children == [] and tab.parent is m.map.root


@pytest.mark.parametrize('zoom,pan', [(1.0, 0), (0.55, 35)])
def test_qml_double_click_empty_canvas(project, app, zoom, pan, actiondraw_window):
    from PySide6.QtCore import QPointF
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    parent = m.map.find(next(iter(m.links)))
    a, b = [parent.add_child(t) for t in ('A', 'B')]
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')
    viewport = window.findChild(QObject, 'mindmapViewport')
    editor = native_editor(window)
    box = m._layout()[a]
    pane.setProperty('zoom', zoom)
    pane.setProperty('panX', pan - (box.x + box.width / 2) * zoom)
    pane.setProperty('panY', pan)
    QTest.qWait(30)

    def point(x, y):
        return viewport.mapToScene(QPointF(viewport.width() / 2 + pane.property('panX') + x * zoom,
                                          viewport.height() / 2 + pane.property('panY') + y * zoom)).toPoint()

    boxes = m._layout()
    gap = point(box.x + box.width / 2, (box.y + box.height + boxes[b].y) / 2)
    count = len(list(m.map.walk()))
    QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, gap)
    QTest.qWait(50)
    created = m.map.find(m.selectedId)
    assert len(list(m.map.walk())) == count + 1
    assert parent.children == [a, created, b]
    assert editor.property('visible')
    assert native_editor(window).title.text() == 'New thought'
    QMetaObject.invokeMethod(editor, 'reject')
    QTest.qWait(50)
    assert len(list(m.map.walk())) == count
    assert m.map.find(created.id) is None
    QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, gap)
    QTest.qWait(50)
    created = m.map.find(m.selectedId)
    assert editor.isVisible()
    QMetaObject.invokeMethod(editor, 'accept')
    QTest.qWait(50)
    assert len(list(m.map.walk())) == count + 1
    box = m._layout()[created]
    QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, point(box.x + box.width / 2, box.center_y))
    QTest.qWait(50)
    assert editor.property('visible') and len(list(m.map.walk())) == count + 1
    QMetaObject.invokeMethod(editor, 'reject')
    QTest.qWait(50)
    start = viewport.mapToScene(QPointF(30, 30)).toPoint()
    previous_pan = pane.property('panX')
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(window, start + QPoint(30, 10), 30)
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, start + QPoint(30, 10))
    assert pane.property('panX') != previous_pan
    assert len(list(m.map.walk())) == count + 1 and not editor.property('visible')
    QTest.mouseDClick(window, Qt.LeftButton, Qt.ControlModifier, start)
    assert len(list(m.map.walk())) == count + 1
    window.close()


def test_bold_selection_history_and_persistence(project):
    m = project[0].mindmap
    tab = m.map.find(next(iter(m.links)))
    child = tab.add_child('Medium length thought')
    untouched = tab.add_child('Untouched')
    m.select(tab.id)
    m.select(child.id, 'add')
    child.style.bold = True
    before = m.to_dict()
    m.toggleBold()
    assert tab.style.bold and child.style.bold and not untouched.style.bold
    assert all(n['bold'] for n in m.nodes if n['id'] in m.selectedIds)
    assert project[0].hasUnsavedChanges()
    assert len(m._undo) == 1
    after = m.to_dict()
    m.undo()
    assert m.to_dict() == before
    m.redo()
    assert m.to_dict() == after
    m.load(after)
    assert m.to_dict() == after
    m.select(tab.id)
    m.select(child.id, 'add')
    m.toggleBold()
    assert not m.map.find(tab.id).style.bold
    assert not m.map.find(child.id).style.bold


def test_qml_ctrl_b_toggles_node_font_and_respects_editor(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    node = m.map.root.add_child('Medium length thought')
    normal_width = m._layout()[node].width
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    m.select(node.id)

    def label(item):
        if item.objectName() == 'mindmapNodeText_' + node.id:
            return item
        for child in item.childItems():
            found = label(child)
            if found is not None:
                return found
        return None

    QTest.keyClick(key_target(window), Qt.Key_B, Qt.ControlModifier)
    QTest.qWait(30)
    assert node.style.bold
    assert label(window.contentItem()).property('font').bold()
    assert m._layout()[node].width > normal_width
    QTest.keyClick(key_target(window), Qt.Key_B, Qt.ControlModifier)
    QTest.qWait(30)
    assert not node.style.bold
    assert not label(window.contentItem()).property('font').bold()
    QTest.keyClick(key_target(window), Qt.Key_F2)
    QTest.qWait(30)
    before = m.to_dict()
    QTest.keyClick(key_target(window), Qt.Key_B, Qt.ControlModifier)
    assert m.to_dict() == before
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    window.close()


def test_mindmap_compact_menu_keyboard_and_help(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')
    toolbar = window.findChild(QObject, 'mindmapToolbar')
    viewport = window.findChild(QObject, 'mindmapViewport')
    button = window.findChild(QObject, 'mindmapActionsButton')
    menu = window.findChild(QObject, 'mindmapActionsMenu')
    help_dialog = window.findChild(QObject, 'mindmapHelpDialog')
    assert toolbar.height() < 60
    view_toolbar = window.findChild(QObject, 'mindmapViewToolbar')
    assert viewport.height() > pane.height() - 90 - view_toolbar.height() - 8
    button.forceActiveFocus()
    QTest.keyClick(key_target(window), Qt.Key_Space)
    QTest.qWait(40)
    assert menu.property('visible')
    assert not pane.property('shortcutsEnabled')
    QTest.keyClick(key_target(window), Qt.Key_Down)
    assert menu.property('currentIndex') >= 0
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    QTest.qWait(40)
    assert not menu.property('visible') and pane.hasActiveFocus()
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     button.mapToScene(button.boundingRect().center()).toPoint())
    QTest.qWait(40)
    help_item = window.findChild(QObject, 'mindmapHelpAction')
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     help_item.mapToScene(help_item.boundingRect().center()).toPoint())
    QTest.qWait(40)
    assert help_dialog.property('visible') and not menu.property('visible')
    assert not pane.property('shortcutsEnabled')
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    QTest.qWait(40)
    assert not help_dialog.property('visible') and pane.hasActiveFocus()
    window.close()


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('target_index,before', [(0, True), (1, True), (1, False)])
def test_add_sibling_relative_order_side_history(project, side, target_index, before):
    from actiondraw._vendor.pyplane.layout import assigned_sides
    m = project[0].mindmap
    parent = m.map.root
    a = parent.add_child('A', side=side)
    b = parent.add_child('B', side=side)
    target = [a, b][target_index]
    old_ids = [n.id for n in parent.children]
    old_sides = {n.id: s for n, s in assigned_sides(m.map).items()}
    original = m.to_dict()
    m.searchText('A')
    assert m.addSiblingRelative(target.id, before)
    new = m.map.find(m.selectedId)
    expected = old_ids[:]
    expected.insert(old_ids.index(target.id) + (0 if before else 1), new.id)
    assert [n.id for n in parent.children] == expected
    sides = {n.id: s for n, s in assigned_sides(m.map).items()}
    assert sides[new.id] == side
    assert all(sides[key] == value for key, value in old_sides.items())
    assert new.text == 'New thought' and not m.searchQuery
    after = m.to_dict()
    m.undo()
    assert m.to_dict() == original
    m.redo()
    assert m.to_dict() == after and m.selectedId == new.id


def test_add_sibling_relative_scope_validation(project):
    m = project[0].mindmap
    root_id, tab_id = next(iter(m.links.items()))
    root = m.map.find(root_id)
    child = root.add_child('Child')
    outside = m.map.root.add_child('Outside')
    m.set_scope(tab_id)
    original = m.to_dict()
    for node_id in [root_id, outside.id, m.map.root.id, 'missing']:
        assert not m.addSiblingRelative(node_id, True)
        assert m.to_dict() == original
    assert m.addSiblingRelative(child.id, False)
    assert root.children[-1].id == m.selectedId
    assert root.children[0] is child


@pytest.mark.parametrize('zoom,before', [(0.6, True), (1.5, False)])
def test_qml_sibling_insertion_controls(project, app, zoom, before, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    a = m.map.root.add_child('Alpha insertion target', side='right')
    b = m.map.root.add_child('Beta', side='right')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    # Keep the wider checkbox cards on screen at 1.5x so no reveal pan is needed.
    window.setWidth(1300)
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')
    viewport = window.findChild(QObject, 'mindmapViewport')
    def visual_item(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = visual_item(child, name)
            if found is not None:
                return found
        return None

    above = visual_item(window.contentItem(), 'mindmapAddAbove')
    below = visual_item(window.contentItem(), 'mindmapAddBelow')
    assert not above.property('visible')
    m.select(a.id)
    pane.setProperty('zoom', zoom)
    pane.setProperty('panX', -140)
    pane.setProperty('panY', 50)
    QTest.qWait(30)
    assert (above if before else below).property('visible')
    assert above.width() == 24 and above.height() == 24
    pane.setProperty('zoom', 0.2)
    assert below.y() >= above.y() + above.height()
    pane.setProperty('zoom', zoom)
    # Hovering another node must not move the selected node's controls.
    box = m._layout()[b]
    from PySide6.QtCore import QPointF
    center = viewport.mapToScene(QPointF(viewport.width() / 2 - 140 + (box.x + box.width / 2) * zoom,
                                         viewport.height() / 2 + 50 + box.center_y * zoom)).toPoint()
    QTest.mouseMove(window, center)
    QTest.qWait(30)
    assert pane.property('hoveredNodeId') == b.id
    button = above if before else below
    assert m.selectedId == a.id
    box = m._layout()[a]
    expected_y = (viewport.height() / 2 + 50 + box.center_y * zoom
                  + (-1 if before else 1) * (box.height * zoom / 2 + button.height() / 2 + 8))
    assert button.y() + button.height() / 2 == pytest.approx(expected_y)
    point = button.mapToScene(button.boundingRect().center()).toPoint()
    QTest.mouseMove(window, point)
    QTest.qWait(180)
    assert m.selectedId == a.id and button.property('visible')
    original_ids = [n.id for n in m.map.root.children]
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point)
    QTest.qWait(40)
    new = m.map.find(m.selectedId)
    expected = original_ids[:]
    expected.insert(original_ids.index(a.id) + (0 if before else 1), new.id)
    assert [n.id for n in m.map.root.children] == expected
    assert new.text == 'New thought'
    editor = native_editor(window)
    assert editor.property('visible') and not above.property('visible')
    assert pane.property('panX') == -140 and pane.property('panY') == 50
    QMetaObject.invokeMethod(editor, 'reject')
    QTest.qWait(40)
    assert m.map.find(new.id) is None
    assert [n.id for n in m.map.root.children] == original_ids
    assert m.selectedId == a.id
    m.select(m.view_root.id)
    QTest.mouseMove(window, QPoint(5, 5))
    QTest.qWait(180)
    assert not above.property('visible')
    window.close()


def filter_tabs(project, scores):
    m, tabs = project[0].mindmap, project[1]
    while len(tabs.getAllTabs()) < len(scores):
        tabs.addTab('Priority ' + str(len(tabs.getAllTabs())))
    for tab, score in zip(tabs.getAllTabs(), scores):
        tab.priority_score = score
    m.reconcile()
    return [m.map.find(next(key for key, value in m.links.items() if value == tab.id))
            for tab in tabs.getAllTabs()]


def test_priority_filter_cutoffs_ties_and_persistence(project):
    m = project[0].mindmap
    low, middle, high, tied = filter_tabs(project, [-10, 0, 10, 10])
    loose = m.map.root.add_child('Unscored')
    detail = high.add_child('Detail')
    original = m.to_dict()
    history = len(m._undo)
    original_sides = {n.id: box.x > 0 for n, box in m._layout().items()}
    m.select(low.id)
    m.setPriorityFilter(0)
    assert m.priorityFilterEnabled and m.priorityFilterText == 'Score ≥ 10'
    assert set(m._layout()) == {m.view_root, high, tied, detail}
    assert m.selectedId == m.view_root.id
    assert all((box.x > 0) == original_sides[n.id] for n, box in m._layout().items())
    m.setPriorityFilter(0.5)
    assert set(m._layout()) == {m.view_root, middle, high, tied, detail}
    m.setPriorityFilter(0.99)
    assert low not in m._layout() and loose not in m._layout()
    m.setPriorityFilter(1)
    assert low in m._layout() and loose in m._layout()
    assert m.priorityFilterText == 'All'
    assert m.to_dict() == original and len(m._undo) == history
    m.setPriorityFilter(float('nan'))
    assert m.priorityFilter == 1


def test_priority_filter_nested_branches_search_and_scope(project):
    m = project[0].mindmap
    low, high, nested_low = filter_tabs(project, [0, 10, 1])
    high.move_to(low)
    nested_low.move_to(high)
    kept = high.add_child('Guest kept')
    hidden = low.add_child('Guest hidden')
    excluded = nested_low.add_child('Guest excluded')
    high.folded = True
    m.setPriorityFilter(0)
    assert set(m._layout()) == {m.view_root, low, high}
    assert m._priority_nodes() == {m.view_root, low, high, kept}
    m.searchText('Guest')
    assert m.searchMatchCount == 1 and m.selectedId == kept.id
    assert not high.folded and kept in m._layout()
    m.setPriorityFilter(1)
    assert m.searchMatchCount == 3
    m.select(hidden.id)
    m.setPriorityFilter(0)
    assert m.selectedId == low.id
    m.select(kept.id)
    m.select(excluded.id, 'add')
    m.setPriorityFilter(0)
    assert m.selectedIds == [kept.id]
    m.set_scope(m.links[high.id])
    assert m.priorityFilter == 1
    m.setPriorityFilter(0)
    assert set(m._layout()) == {high, kept}
    m.load(m.to_dict())
    assert m.priorityFilter == 1


def test_priority_filter_equal_missing_and_live_scores(project):
    m = project[0].mindmap
    a, b = filter_tabs(project, [0.1, 0.1])
    loose = m.view_root.add_child('Loose')
    m.setPriorityFilter(0)
    assert set(m._layout()) == {m.view_root, a, b}
    m.setPriorityFilter(0.3)
    assert set(m._layout()) == {m.view_root, a, b}
    m.setPriorityFilter(0)
    project[1].getAllTabs()[0].priority_score = -2
    project[1].priorityRanksChanged.emit()
    assert a not in m._layout() and b in m._layout()
    for tab in project[1].getAllTabs():
        tab.include_in_priority_plot = False
    project[1].priorityRanksChanged.emit()
    assert not m.priorityFilterEnabled and m.priorityFilter == 1
    assert loose in m._layout()
    m.setPriorityFilter(0)
    assert m.priorityFilter == 1


def test_priority_filter_creation_reveal_and_compaction(project):
    m = project[0].mindmap
    low, high = filter_tabs(project, [0, 10])
    low.side = high.side = 'right'
    for i in range(5):
        low.add_child(str(i))
    old_height = max(b.y + b.height for b in m._layout().values()) - min(b.y for b in m._layout().values())
    m.setPriorityFilter(0)
    boxes = m._layout()
    assert max(b.y + b.height for b in boxes.values()) - min(b.y for b in boxes.values()) < old_height
    m.select(high.id)
    m.addThought(False)
    assert m.priorityFilter == 0 and m.map.find(m.selectedId) in m._layout()
    m.addSiblingRelative(high.id, False)
    assert m.priorityFilter == 1 and m.map.find(m.selectedId) in m._layout()
    m.setPriorityFilter(0)
    m.toggleBookmark(low.id)
    m.jumpToBookmark(low.id)
    assert m.priorityFilter == 1 and m.selectedId == low.id
    m.setPriorityFilter(0)
    m.reveal_reminder(low.id)
    assert m.priorityFilter == 1 and m.selectedId == low.id


def test_qml_priority_filter_slider_and_creation(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    low, high = filter_tabs(project, [0, 10])
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')
    slider = window.findChild(QObject, 'mindmapPriorityFilter')
    label = window.findChild(QObject, 'mindmapPriorityFilterText')
    pane.setProperty('zoom', 0.8)
    pan = (pane.property('panX'), pane.property('panY'))
    start = slider.mapToScene(QPoint(int(slider.width()) - 1, int(slider.height() / 2))).toPoint()
    end = slider.mapToScene(QPoint(1, int(slider.height() / 2))).toPoint()
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(window, end, 30)
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, end)
    assert m.priorityFilter < 0.1 and low not in m._layout()
    assert label.property('text').startswith('Score ≥')
    assert pane.property('zoom') == 0.8
    assert (pane.property('panX'), pane.property('panY')) == pan
    slider.forceActiveFocus()
    assert not pane.property('shortcutsEnabled')
    selection = m.selectedId
    QTest.keyClick(key_target(window), Qt.Key_Right)
    assert m.priorityFilter > 0 and m.selectedId == selection
    count = len(list(m.map.walk()))
    QTest.keyClick(key_target(window), Qt.Key_Return)
    assert len(list(m.map.walk())) == count
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, end)
    QTest.mouseMove(window, start, 30)
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, start)
    assert m.priorityFilter == 1 and label.property('text') == 'All'
    m.setPriorityFilter(0)
    assert slider.property('value') == 0
    viewport = window.findChild(QObject, 'mindmapViewport')
    point = viewport.mapToScene(QPoint(10, 10)).toPoint()
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, point)
    assert pane.property('shortcutsEnabled')
    m.select(high.id)
    QTest.keyClick(key_target(window), Qt.Key_Return)
    QTest.qWait(30)
    assert m.priorityFilter == 1 and slider.property('value') == 1
    assert native_editor(window).property('visible')
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    window.close()


def test_qml_double_click_tab_safeguards(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    node_id, tab_id = next(iter(m.links.items()))
    ordinary = m.map.find(node_id).add_child('Thought')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    activated = []
    m.tabActivated.connect(activated.append)

    def center(node_id):
        def find(item):
            if item.objectName() == 'mindmapNode_' + node_id:
                return item
            for child in item.childItems():
                found = find(child)
                if found is not None:
                    return found
            return None
        item = find(window.contentItem())
        return item.mapToScene(item.boundingRect().center()).toPoint()

    for modifier in (Qt.ControlModifier, Qt.ShiftModifier, Qt.AltModifier, Qt.MetaModifier):
        QTest.mouseDClick(window, Qt.LeftButton, modifier, center(node_id))
        assert not activated and pm.mindmapVisible
    m.select(ordinary.id)
    m.cutSelected()
    QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, center(node_id))
    assert not activated and m.canPaste and m.selectedId == node_id
    m.cancelCut()
    m.set_scope(tab_id)
    QTest.qWait(50)
    QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, center(node_id))
    assert not activated and pm.mindmapVisible
    assert not native_editor(window).property('visible')
    QTest.mouseDClick(window, Qt.LeftButton, Qt.NoModifier, center(ordinary.id))
    QTest.qWait(30)
    assert native_editor(window).property('visible')
    assert m.selectedId == ordinary.id and not activated
    QTest.keyClick(key_target(window), Qt.Key_Escape)
    window.close()


def test_mindmap_add_selected_to_plan_mixes_nodes_and_tabs_without_duplicates(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    node_id = thought(m, 'Write launch brief')
    tab_node_id = next(iter(m.links))
    m.select(node_id)
    m.select(tab_node_id, 'toggle')

    assert m.addSelectedToPlan(13)
    items = pm.getKanbanItems()
    planned = [item for item in items if item['kanbanStatus'] == 'in_progress'
               and item['kanbanSlotHour'] == 13]
    assert {item['sourceType'] for item in planned} == {'node', 'tab'}
    assert {item['name'] for item in planned} == {'Write launch brief', tabs.getAllTabs()[0].name}
    assert next(option for option in m.planHourOptions if option['hour'] == 13)['label'] == '13:00 (2 tasks)'

    assert m.addSelectedToPlan(14)
    items = pm.getKanbanItems()
    assert len([item for item in items if item['sourceId'] == node_id]) == 1
    assert len([item for item in items if item['sourceId'] == tabs.getAllTabs()[0].id]) == 1
    assert next(option for option in m.planHourOptions if option['hour'] == 13)['count'] == 0
    assert next(option for option in m.planHourOptions if option['hour'] == 14)['label'] == '14:00 (2 tasks)'

    assert m.addSelectedToReady()
    ready = [item for item in pm.getKanbanItems() if item['kanbanStatus'] == 'ready']
    assert {item['sourceType'] for item in ready} == {'node', 'tab'}
    assert len(ready) == 2
    assert m.planReadyLabel == 'Ready (2 tasks)'
    assert next(option for option in m.planHourOptions if option['hour'] == 14)['count'] == 0


def test_mindmap_plan_roundtrip_delete_cleanup_and_undo(project):
    _, tabs, _, _ = project
    m = project[0].mindmap
    node_id = thought(m, 'Persisted plan item')
    assert m.addSelectedToPlan(15)
    payload = m.to_dict()

    restored = MindMapController(tabs)
    restored.load(payload)
    assert restored._kanban[node_id] == payload['kanban'][node_id]
    assert restored._kanban[node_id]['status'] == 'in_progress'
    assert restored._kanban[node_id]['slot_hour'] == 15
    assert restored._kanban[node_id]['added_at'] > 0
    assert restored.plannedNodeItems()[0]['name'] == 'Persisted plan item'

    restored.select(node_id)
    restored.deleteSelected()
    assert node_id not in restored._kanban
    restored.undo()
    assert restored._kanban[node_id] == payload['kanban'][node_id]
    assert restored._kanban[node_id]['status'] == 'in_progress'
    assert restored._kanban[node_id]['slot_hour'] == 15
    assert restored._kanban[node_id]['added_at'] > 0


def test_mixed_kanban_lane_actions_and_unschedule_preserve_sources(project):
    pm, tabs, _, _ = project
    m = pm.mindmap
    node_id = thought(m, 'Move through board')
    tab_node_id = next(iter(m.links))
    m.select(node_id)
    m.select(tab_node_id, 'toggle')
    assert m.addSelectedToPlan(15)

    assert pm.postponeKanbanItems(15)
    scheduled = [item for item in pm.getKanbanItems()
                 if item['kanbanStatus'] == 'in_progress']
    assert {item['kanbanSlotHour'] for item in scheduled} == {16}
    assert pm.moveKanbanItemsBack('in_progress', 16)
    assert all(item['kanbanStatus'] == 'ready' for item in pm.getKanbanItems())
    assert pm.clearKanbanItems('ready', -1)
    assert all(item['kanbanStatus'] == 'todo' for item in pm.getKanbanItems())

    tab_id = tabs.getAllTabs()[0].id
    assert pm.removeKanbanItem('node:' + node_id)
    assert pm.removeKanbanItem('tab:' + tab_id)
    assert m.map.find(node_id) is not None
    assert tabs.getAllTabs()[0].id == tab_id
    assert pm.getKanbanItems() == []


def test_add_to_plan_qml_exposes_live_hour_menu_and_mixed_board_api():
    qml_dir = Path(__file__).parents[1] / 'actiondraw' / 'qml_ui'
    pane_qml = (qml_dir / 'components' / 'MindMapPane.qml').read_text(encoding='utf-8')
    board_qml = (qml_dir / 'KanbanWindow.qml').read_text(encoding='utf-8')

    assert 'title: "Add to plan"' in pane_qml
    assert 'pane.controller.planHourOptions' in pane_qml
    assert 'pane.controller.addSelectedToPlan(modelData.hour)' in pane_qml
    assert 'pane.controller.planReadyLabel' in pane_qml
    assert 'pane.controller.addSelectedToReady()' in pane_qml
    assert 'model: root.boardItems' in board_qml
    assert 'projectManagerRef.removeKanbanItem' in board_qml
    assert 'projectManagerRef.openKanbanItem' in board_qml
    assert 'modelData.sourceLabel' in board_qml


def test_open_kanban_node_reveals_full_mindmap_and_back_returns_to_board(project):
    pm, _, _, _ = project
    m = pm.mindmap
    node_id = thought(m, 'Navigate from kanban')
    m.map.root.folded = True
    assert m.addSelectedToPlan(13)
    reopened = []
    pm.kanbanBoardRequested.connect(lambda: reopened.append(True))

    pm.openKanbanItem('node:' + node_id)

    assert pm.mindmapVisible
    assert not m.tabScoped
    assert m.selectedId == node_id
    assert not m.map.root.folded
    assert pm.canGoBack

    pm.goBack()
    assert reopened == [True]


def test_qml_add_to_plan_ready_action_is_instantiated(project, actiondraw_window):
    pm, tabs, tasks, diagram = project
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    try:
        ready_action = window.findChild(QObject, 'mindmapAddToPlanReady')
        assert ready_action is not None
        assert ready_action.property('text') == 'Ready (0 tasks)'
    finally:
        window.close()


def test_deadline_state_persistence_history_and_completion(project, monkeypatch):
    m = project[0].mindmap
    node = m.map.root.add_child('Deadline')
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: 1000.0)
    assert m.setDeadline(node.id, 25)
    saved = m.to_dict()
    assert saved['deadlines'][node.id] == {'start': 1000.0, 'duration': 1500}
    assert next(n for n in m.nodes if n['id'] == node.id)['deadlineActive']
    restored = MindMapController()
    restored.load(saved)
    assert restored.deadlines == m.deadlines
    legacy = copy.deepcopy(saved)
    del legacy['deadlines']
    restored.load(legacy)
    assert restored.deadlines == {}
    m.select(node.id)
    m.toggleCompleted()
    assert m.deadlines == saved['deadlines']
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: 2000.0)
    m.setDeadline(node.id, 10)
    assert m.deadlines[node.id] == {'start': 2000.0, 'duration': 600}
    m.undo()
    assert m.deadlines == saved['deadlines']
    m.redo()
    assert m.deadlines[node.id]['start'] == 2000
    m.clearDeadline(node.id)
    assert node.id not in m.deadlines
    m.undo()
    assert node.id in m.deadlines
    m.deleteSelected()
    assert node.id not in m.deadlines
    m.undo()
    assert node.id in m.deadlines


@pytest.mark.parametrize('minutes', [0, -1, 1.5, True, '25', 2147483648])
def test_deadline_rejects_invalid_duration(project, minutes):
    m = project[0].mindmap
    before = m.to_dict()
    assert not m.setDeadline(m.map.root.id, minutes)
    assert not m.setDeadline('missing', 25)
    assert m.to_dict() == before


@pytest.mark.parametrize('deadline', [
    None, {}, {'start': True, 'duration': 60},
    {'start': float('nan'), 'duration': 60},
    {'start': 0, 'duration': float('inf')},
    {'start': 0, 'duration': 0}, {'start': 0, 'duration': -60},
    {'start': 10**400, 'duration': 60},
])
def test_deadline_rejects_malformed_saved_state(project, deadline):
    m = project[0].mindmap
    saved = m.to_dict()
    saved['deadlines'] = {m.map.root.id: deadline}
    with pytest.raises(ValueError, match='deadline'):
        m.decode(saved)


def test_qml_deadline_menu_countdown_and_badge_layout(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    node = m.map.root.add_child('Timed node')
    other = m.map.root.add_child('Second timer')
    m.set_reminder(node.id, time.time() + 3600)
    m.toggleMeasureProgress(node.id)
    m.setDeadline(other.id, 10)
    saved = m.to_dict()
    # Simulate reopening after the second timer elapsed while the app was closed.
    saved['deadlines'][other.id]['start'] -= 601
    m.load(saved)
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def visual(name, item=None):
        item = item or window.contentItem()
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = visual(name, child)
            if found is not None:
                return found
        return None

    def invoke(obj, method):
        assert QMetaObject.invokeMethod(obj, method)

    try:
        pane = window.findChild(QObject, 'mindmapPane')
        assert visual('mindmapDeadlineText_' + other.id).property('text') == '0:00'
        menu = window.findChild(QObject, 'mindmapNodeMenu')
        action = window.findChild(QObject, 'mindmapSetDeadline')
        dialog = window.findChild(QObject, 'mindmapDeadlineDialog')
        field = window.findChild(QObject, 'mindmapDeadlineMinutes')
        menu.setProperty('targetNodeId', node.id)
        invoke(menu, 'open')
        QTest.qWait(30)
        assert action.property('text') == 'Set deadline'
        invoke(action, 'triggered')
        invoke(menu, 'close')
        QTest.qWait(30)
        assert field.property('text') == '25'
        invoke(dialog, 'reject')
        assert node.id not in m.deadlines
        invoke(action, 'triggered')
        QTest.qWait(30)
        field.setProperty('text', '0')
        assert not field.property('acceptableInput')
        field.setProperty('text', '25')
        invoke(dialog, 'accept')
        QTest.qWait(30)
        assert m.deadlines[node.id]['duration'] == 1500
        text_name = 'mindmapDeadlineText_' + node.id
        bar_name = 'mindmapDeadlineBar_' + node.id
        assert visual(text_name).property('text') == '25:00'
        assert visual(bar_name).property('timerColor').name() == '#2ecc71'
        m.setDeadline(other.id, 10)
        QTest.qWait(30)
        start = m.deadlines[node.id]['start']
        history = len(m._undo)
        # Prime the reminder poll's initial date-label refresh before observing
        # countdown-only updates; its first timer tick otherwise races this check.
        pm._processReminderTimers()
        scene_events = []
        m.sceneChanged.connect(lambda: scene_events.append(True))
        pane.setProperty('deadlineNow', start + 900)
        assert visual(text_name).property('text') == '10:00'
        assert visual(bar_name).property('progress') == pytest.approx(0.4)
        assert visual(bar_name).property('timerColor').name() == '#f39c12'
        pane.setProperty('deadlineNow', start + 1501)
        assert visual(text_name).property('text') == '0:00'
        assert visual(bar_name).property('timerColor').name() == '#e74c3c'
        assert visual('mindmapDeadlineFill_' + node.id).width() == 0
        assert visual(bar_name).isVisible()
        assert len(m._undo) == history
        assert scene_events == []
        reminder = visual('mindmapReminderBadge_' + node.id)
        progress = visual('mindmapProgressBadge_' + node.id)
        assert progress.y() + progress.height() <= reminder.y()
        assert reminder.y() + reminder.height() <= visual(bar_name).y()
        pane.setProperty('deadlineNow', start)
        QTest.qWait(1100)
        assert pane.property('deadlineNow') > start
        assert len(m._undo) == history
        assert scene_events == []
        invoke(menu, 'open')
        QTest.qWait(30)
        assert action.property('text') == 'Update deadline'
        invoke(action, 'triggered')
        invoke(menu, 'close')
        QTest.qWait(30)
        field.setProperty('text', '5')
        invoke(dialog, 'accept')
        assert m.deadlines[node.id]['duration'] == 300
        invoke(window.findChild(QObject, 'mindmapClearDeadline'), 'triggered')
        QTest.qWait(30)
        assert not visual(bar_name).isVisible()
        assert other.id in m.deadlines
    finally:
        window.close()


def test_startup_empty_tab_and_explicit_canvas_navigation(project):
    pm, tabs, tasks, diagram = project
    assert pm.mindmapVisible and not pm.mindmap.tabScoped
    assert not pm.hasUnsavedChanges()
    tabs.addTab('Empty')
    pm.switchTab(1)
    assert pm.mindmapVisible and pm.mindmap.tabScoped
    assert pm.mindmap.view_root.id in pm.mindmap.links
    assert not pm.mindmap.view_root.children
    pm.showTabCanvas()
    assert not pm.mindmapVisible
    pm.switchTab(0)
    tasks.addTask('Task', -1)
    diagram.addTask(0, 20, 20)
    pm.showMindmap()
    pm.openTabTask(0, 0)
    assert not pm.mindmapVisible and diagram.currentTaskIndex == 0
    pm.goBack()
    assert pm.mindmapVisible and not pm.mindmap.tabScoped
    # Reopening the already-focused task still records the view transition.
    pm.openTabTask(0, 0)
    assert not pm.mindmapVisible and pm.canGoBack
    pm.goBack()
    assert pm.mindmapVisible and not pm.mindmap.tabScoped


def test_thought_wandering_selection_and_state(project, monkeypatch):
    pm, tabs, tasks, diagram = project
    tabs.addTab('Second')
    tabs.addTab('Third')
    diagram.addBox(10, 20, 'Saved before wandering')
    for target in (1, 2):
        pm.switchTab(0)

        def choose(candidates):
            assert candidates == [1, 2]
            return target

        monkeypatch.setattr('task_model.random.choice', choose)
        pm.openRandomTab()
        assert tabs.currentTabIndex == target
        assert diagram.count == 0
    pm.switchTab(0)
    assert diagram.count == 1
    assert diagram.data(diagram.index(0, 0), diagram.TextRole) == 'Saved before wandering'


def test_thought_wandering_without_alternatives(project, monkeypatch):
    pm, tabs, tasks, diagram = project

    def unexpected_choice(candidates):
        pytest.fail('No random choice should occur without another tab')

    monkeypatch.setattr('task_model.random.choice', unexpected_choice)
    pm.openRandomTab()
    assert tabs.currentTabIndex == 0
    ProjectManager(tasks, diagram).openRandomTab()


def test_mindmap_companion_tools_responsive_and_live_assessment(project, app, actiondraw_window, monkeypatch):
    pm, tabs, tasks, diagram = project
    # These width thresholds assume the expanded sidebar, independent of saved preferences.
    monkeypatch.setattr(pm, "_sidebar_expanded", True)
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(m.toString() for m in messages))
    window = engine.rootObjects()[0]
    window.show()
    pane = window.findChild(QObject, 'mindmapPane')
    toolbar = window.findChild(QObject, 'mindmapToolbar')
    buttons = [window.findChild(QObject, name) for name in (
        'mindmapAssessmentButton', 'mindmapActionPaintButton', 'mindmapCausalDiagramButton')]
    wandering = window.findChild(QObject, 'mindmapThoughtWanderingButton')
    assert not wandering.property('enabled')
    assert QQmlProperty(wandering, 'Accessible.name', qmlContext(wandering)).read() == 'Thought wandering'
    assert QQmlProperty(wandering, 'ToolTip.text', qmlContext(wandering)).read() == 'Thought wandering'
    heights = []
    for width, compact in [(1440, False), (1100, True), (800, True)]:
        window.resize(width, 760)
        QTest.qWait(80)
        assert toolbar.property('compactTools') == compact
        heights.append(toolbar.height())
        visible_children = sorted((c for c in toolbar.childItems() if c.isVisible() and c.width() > 0), key=lambda c: c.x())
        assert all(c.x() >= 0 and c.x() + c.width() <= toolbar.width() + 1 for c in visible_children)
        assert all(a.x() + a.width() <= b.x() + 1 for a, b in zip(visible_children, visible_children[1:]))
        assert all(b.isVisible() and b.width() >= 32 for b in buttons)
        assert wandering.isVisible() and wandering.width() == 32
        assert wandering.x() >= buttons[-1].x() + buttons[-1].width()
    assert max(heights) == min(heights) and max(heights) < 60
    assert pane.hasActiveFocus()
    tabs.setAssessment(0, 10, 10, True)
    assert pane.property('assessmentLevel') == tabs.getAssessmentLevel(0) == 4
    tabs.addTab('Second')
    diagram.addBox(10, 20, 'Wandering preserves this')
    assert wandering.property('enabled')
    for expected in (1, 0):
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                        wandering.mapToScene(wandering.boundingRect().center()).toPoint())
        QTest.qWait(30)
        assert tabs.currentTabIndex == expected
    assert diagram.count == 1
    assert diagram.data(diagram.index(0, 0), diagram.TextRole) == 'Wandering preserves this'
    pm.switchTab(1)
    assert pane.property('assessmentLevel') == tabs.getAssessmentLevel(1) == 0
    assert 'Second' in buttons[0].property('toolTipText')
    pm.showMindmap()
    window.resize(1440, 760)
    QTest.qWait(80)
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     buttons[0].mapToScene(buttons[0].boundingRect().center()).toPoint())
    QTest.qWait(30)
    assert pane.property('toolDialogOpen') and not pane.property('shortcutsEnabled')
    QMetaObject.invokeMethod(window.findChild(QObject, 'assessmentDialog'), 'close')
    QTest.qWait(30)
    assert pane.hasActiveFocus() and pane.property('shortcutsEnabled')
    for button, ref in zip(buttons[1:], ('actionPaintWindowRef', 'causalModelWindowRef')):
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         button.mapToScene(button.boundingRect().center()).toPoint())
        QTest.qWait(30)
        companion = window.property(ref)
        assert companion is not None and companion.isVisible()
        companion.close()
        window.requestActivate()
        QTest.qWait(30)
        assert pane.hasActiveFocus()
    assert not warnings
    window.setProperty('suppressClosePrompt', True)
    window.close()


def test_mindmap_context_menu_bundled_icons(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    menu = window.findChild(QObject, 'mindmapNodeMenu')
    menu.setProperty('targetNodeId', pm.mindmap.selectedId)
    QMetaObject.invokeMethod(menu, 'open')
    app.processEvents()
    for name, icon in [('mindmapSetDeadline', 'timer'), ('mindmapSetReminder', 'bell'),
                       ('mindmapBookmarkMenuItem', 'bookmark'), ('mindmapMoveUp', 'up'),
                       ('mindmapAddToPlanMenu', 'calendar'), ('mindmapContextExportMenu', 'export')]:
        item = window.findChild(QObject, name)
        source = QQmlProperty.read(item, 'icon.source')
        assert source.toLocalFile().endswith('/' + icon + '.svg')
        assert Path(source.toLocalFile()).is_file()
        assert QQmlProperty.read(item, 'icon.width') == 16
    move = window.findChild(QObject, 'mindmapMoveUp')
    assert not move.property('enabled')
    assert QQmlProperty.read(move, 'icon.color') != QQmlProperty.read(window.findChild(QObject, 'mindmapSetDeadline'), 'icon.color')
    QMetaObject.invokeMethod(menu, 'close')
    window.close()


def test_bulk_folding_history_selection_and_persistence(project):
    m = project[0].mindmap
    root = m.map.root
    branch = root.add_child('Branch')
    nested = branch.add_child('Nested')
    leaf = nested.add_child('Leaf')
    other = root.add_child('Other')
    m.select(leaf.id)
    m.select(other.id, 'add')
    before = m.to_dict()
    history = len(m._undo)
    m.foldAll()
    assert not root.folded and branch.folded and nested.folded
    assert set(m.selectedIds) == {branch.id, other.id}
    assert len(m._undo) == history + 1
    folded = m.to_dict()
    decoded, _ = m.decode(folded)
    assert decoded.find(branch.id).folded
    m.foldAll()
    assert len(m._undo) == history + 1
    m.undo()
    assert m.to_dict() == before
    assert set(m.selectedIds) == {leaf.id, other.id}
    m.redo()
    assert m.to_dict() == folded
    m.unfoldAll()
    assert all(not node.folded for node in m.map.walk())
    history = len(m._undo)
    m.unfoldAll()
    assert len(m._undo) == history
    m.toggleNodeFold(root.id)
    assert m.map.root.folded and m.selectedIds == [root.id]
    m.foldAll()
    assert not m.map.root.folded and m.map.find(branch.id).folded


def test_folding_scope_and_invalid_targets(project):
    m = project[0].mindmap
    root_id, tab_id = next(iter(m.links.items()))
    branch = m.map.find(root_id)
    nested = branch.add_child('Nested')
    nested.add_child('Leaf')
    outside = m.map.root.add_child('Outside')
    outside.add_child('Other leaf')
    m.set_scope(tab_id)
    branch.folded = True
    before = len(m._undo)
    for key in [outside.id, 'missing', nested.children[0].id]:
        m.toggleNodeFold(key)
    assert len(m._undo) == before
    m.foldAll()
    assert not branch.folded and nested.folded and not outside.folded
    outside.folded = True
    m.unfoldAll()
    assert not nested.folded and outside.folded


def test_bulk_folding_preserves_filter_and_expands_hidden_branches(project):
    m = project[0].mindmap
    low, high = filter_tabs(project, [0, 10])
    low_child = low.add_child('Low child')
    high_child = high.add_child('High child')
    low_child.add_child('Hidden leaf')
    high_child.add_child('Visible leaf')
    m.setPriorityFilter(0)
    m.foldAll()
    assert low.folded and low_child.folded and high.folded and high_child.folded
    assert m.priorityFilter == 0
    m.unfoldAll()
    assert not any(node.folded for node in m.map.walk())
    assert m.priorityFilter == 0
    assert low not in m._layout() and high_child in m._layout()


def test_empty_map_folding_is_noop(app):
    m = MindMapController()
    before = m.to_dict()
    m.foldAll()
    m.unfoldAll()
    m.toggleNodeFold(m.view_root.id)
    assert m.to_dict() == before and not m.canUndo


def test_qml_fold_buttons_and_view_toolbar(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    root_id = next(iter(m.links))
    branch = m.map.find(root_id)
    branch.note = 'Notes alongside the fold control'
    tabs.setAssessment(0, 10, 10, True)
    child = branch.add_child('Child')
    child.add_child('Leaf')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')

    def visual_item(item, name):
        if item.objectName() == name:
            return item
        for sub in item.childItems():
            found = visual_item(sub, name)
            if found is not None:
                return found
        return None

    activated = []
    m.tabActivated.connect(lambda *args: activated.append(args))
    for folded in [True, False]:
        button = visual_item(window.contentItem(), 'mindmapFold_' + root_id)
        assert button.isVisible() and button.width() >= 32
        bars = visual_item(window.contentItem(), 'mindmapPriority_' + root_id)
        rank = visual_item(window.contentItem(), 'mindmapPriorityRank_' + root_id)
        label = visual_item(window.contentItem(), 'mindmapNodeText_' + root_id)
        assert bars.isVisible() and rank.isVisible()
        assert bars.x() + bars.width() < button.x()
        assert rank.x() + rank.width() <= bars.x()
        assert label.x() + label.width() <= rank.x()
        position = tuple(pane.property(key) for key in ('zoom', 'panX', 'panY'))
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         button.mapToScene(button.boundingRect().center()).toPoint())
        QTest.qWait(30)
        assert m.map.find(root_id).folded == folded
        assert not activated and not pane.property('nodePressed')
        assert tuple(pane.property(key) for key in ('zoom', 'panX', 'panY')) == position
    for width in [1440, 1100, 800]:
        window.resize(width, 760)
        QTest.qWait(50)
        toolbar = window.findChild(QObject, 'mindmapViewToolbar')
        children = sorted((c for c in toolbar.childItems() if c.isVisible() and c.width() > 0), key=lambda c: c.x())
        assert all(c.x() >= 0 and c.x() + c.width() <= toolbar.width() + 1 for c in children)
        assert all(a.x() + a.width() <= b.x() + 1 for a, b in zip(children, children[1:]))
    for name, folded in [('mindmapFoldAll', True), ('mindmapUnfoldAll', False)]:
        button = window.findChild(QObject, name)
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         button.mapToScene(button.boundingRect().center()).toPoint())
        QTest.qWait(30)
        assert m.map.find(root_id).folded == folded
        assert m.map.find(child.id).folded == folded
    window.close()


@pytest.mark.parametrize('now, weekday, expected', [
    ('2026-10-04 12:00', 0, '2026-10-05 08:00'),
    ('2026-10-04 07:00', 6, '2026-10-04 08:00'),
    ('2026-10-04 12:00', 6, '2026-10-04 08:00'),
    ('2026-10-05 12:00', 6, '2026-10-11 08:00'),
    ('2026-03-28 12:00', 6, '2026-03-29 08:00'),
    ('2026-10-24 12:00', 6, '2026-10-25 08:00'),
])
def test_plan_weekdays_local_calendar_and_dst(now, weekday, expected, monkeypatch):
    from datetime import datetime
    old_tz = __import__('os').environ.get('TZ')
    monkeypatch.setenv('TZ', 'Europe/Oslo')
    time.tzset()
    try:
        current = datetime.strptime(now, '%Y-%m-%d %H:%M')
        result = MindMapController._weekday_at(weekday, current)
        assert datetime.fromtimestamp(result).strftime('%Y-%m-%d %H:%M') == expected
    finally:
        if old_tz is None:
            monkeypatch.delenv('TZ')
        else:
            monkeypatch.setenv('TZ', old_tz)
        time.tzset()


def test_plan_schedules_replace_coexist_count_and_history(project, monkeypatch):
    from datetime import datetime
    pm, tabs, _, _ = project
    m = pm.mindmap
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: datetime(2026, 10, 4, 12).timestamp())
    node_id = thought(m, 'Write report')
    linked = next(iter(m.links))
    m._set_selection([node_id, linked])
    assert m.set_reminder(node_id, datetime(2026, 10, 8, 12).timestamp(), False)
    original = copy.deepcopy(m.reminders)
    assert m.scheduleSelectedToWeekday(0)
    assert len(m.plan_schedules) == 2
    assert m.planWeekdayOptions[0]['label'] == 'Monday 5 Oct (2 tasks)'
    assert not m._kanban
    assert tabs.getAllTabs()[0].kanban_status == 'todo'
    entries = pm.getActiveReminders()
    assert len(entries) == 3
    assert sum(e['kind'] == 'kanban_schedule' and e['sendNotification'] for e in entries) == 2
    assert m.planData(node_id)['planState'] == 'pending'
    assert m.planData(linked)['planState'] == 'combined'
    assert m.scheduleSelectedToWeekday(1)
    assert m.planWeekdayOptions[0]['count'] == 0
    assert m.planWeekdayOptions[1]['count'] == 2
    m.undo()
    assert m.planWeekdayOptions[0]['count'] == 2
    m.redo()
    assert m.planWeekdayOptions[1]['count'] == 2
    m.cancelPlanSchedule(node_id)
    assert node_id not in m.plan_schedules
    assert m.reminders == original
    m.undo()
    assert node_id in m.plan_schedules
    m.select(node_id)
    m.deleteSelected()
    assert node_id not in m.plan_schedules
    m.undo()
    assert node_id in m.plan_schedules
    assert not m.scheduleNodeToWeekday('missing', 1)
    assert not m.scheduleSelectedToWeekday(7)


def test_plan_schedule_delivery_catchup_and_no_undo_replay(project, monkeypatch):
    from datetime import datetime
    pm, tabs, _, _ = project
    m = pm.mindmap
    node_id = thought(m, 'Due task')
    linked = next(iter(m.links))
    now = [datetime(2026, 10, 4, 12).timestamp()]
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: now[0])
    m._set_selection([node_id, linked])
    m.scheduleSelectedToWeekday(0)
    m.addSelectedToPlan(14)
    added = m._kanban[node_id]['added_at']
    assert m.planData(node_id)['planState'] == 'combined'
    sent, due, saved = [], [], []
    monkeypatch.setattr(pm, '_publishReminderNotification', lambda *args, **kwargs: sent.append((args, kwargs)))
    monkeypatch.setattr(pm, '_save_after_reminder', lambda: saved.append(True))
    pm.mindmapReminderDue.connect(lambda *args: due.append(args))
    pm._checkPlanSchedules()
    assert not due
    # A project loaded after its due date catches up through the normal timer.
    payload = m.to_dict()
    m.load(payload)
    now[0] = datetime(2026, 10, 6, 10).timestamp()
    pm._processReminderTimers()
    assert not m.plan_schedules
    assert m._kanban[node_id]['status'] == 'ready'
    assert m._kanban[node_id]['added_at'] == added
    assert tabs.getAllTabs()[0].kanban_status == 'ready'
    assert len(due) == len(sent) == 2
    assert all(event[2] is True for event in due)
    assert saved == [True]
    pm._processReminderTimers()
    assert len(due) == 2
    # Same-day scheduling after 08:00 delivers, and history cannot revive it.
    m.select(node_id)
    m.scheduleSelectedToWeekday(1)
    m.editSelected('Edited due task', '')
    pm._checkPlanSchedules()
    assert len(due) == 3
    for _ in range(3):
        m.undo()
        assert not m.plan_schedules
        pm._checkPlanSchedules()
    for _ in range(3):
        m.redo()
        assert not m.plan_schedules
        pm._checkPlanSchedules()
    assert len(due) == 3


def test_plan_persistence_legacy_and_entry_timestamps(project, monkeypatch):
    pm, tabs, _, _ = project
    m = pm.mindmap
    node_id = thought(m)
    clock = [1000.0]
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: clock[0])
    m.addSelectedToReady()
    m.scheduleSelectedToWeekday(0)
    payload = m.to_dict()
    restored = MindMapController(tabs)
    restored.load(payload)
    assert restored.plan_schedules == m.plan_schedules
    assert restored._kanban == m._kanban
    assert 'Added ' in restored.planData(node_id)['planTooltip']
    clock[0] = 2000
    m.setNodeKanbanPlacement(node_id, 'in_progress', 10)
    assert m._kanban[node_id]['added_at'] == 1000
    assert '10:00' in m.planData(node_id)['planTooltip']
    m.removeNodeFromPlan(node_id)
    assert m.planData(node_id)['planState'] == 'pending'
    m.addSelectedToReady()
    assert m._kanban[node_id]['added_at'] == 2000
    del payload['plan_schedules']
    del payload['kanban'][node_id]['added_at']
    restored.load(payload)
    restored.setNodeKanbanPlacement(node_id, 'done')
    assert not restored.plan_schedules
    assert 'Added ' not in restored.planData(node_id)['planTooltip']
    tab = tabs.getAllTabs()[0]
    tabs.setKanbanPlacement(0, 'unscheduled')
    assert tab.kanban_added_at is None
    tabs.setKanbanPlacement(0, 'ready')
    assert tab.kanban_added_at == 2000
    clock[0] = 3000
    tabs.setKanbanPlacement(0, 'in_progress', 12)
    assert tab.kanban_added_at == 2000
    assert pm._build_project_data()['tabs'][0]['kanban_added_at'] == 2000
    assert ProjectManager._loaded_kanban_added_at(None) is None


@pytest.mark.parametrize('value', [None, True, 'tomorrow', float('nan'), float('inf'), 1e300])
def test_plan_schedule_rejects_invalid_saved_timestamps(project, value):
    m = project[0].mindmap
    node_id = thought(m)
    payload = m.to_dict()
    payload['plan_schedules'] = {node_id: {'at': value}}
    with pytest.raises(ValueError, match='timestamp'):
        MindMapController.decode(payload)


def test_plan_badge_reserves_width_only_and_reacts_to_board_changes(project):
    m = project[0].mindmap
    node_id = thought(m, 'A moderately long node title', '')
    before = next(n for n in m.nodes if n['id'] == node_id)
    m.scheduleSelectedToWeekday(0)
    pending = next(n for n in m.nodes if n['id'] == node_id)
    assert pending['height'] == before['height']
    assert pending['width'] == before['width'] + 20
    m.addSelectedToReady()
    both = next(n for n in m.nodes if n['id'] == node_id)
    assert both['width'] == pending['width']
    assert both['height'] == pending['height']
    assert both['planState'] == 'combined'
    m.cancelPlanSchedule(node_id)
    assert m.planData(node_id)['planState'] == 'board'
    m.removeNodeFromPlan(node_id)
    assert not m.planData(node_id)['planVisible']


def test_qml_weekday_actions_reminder_reschedule_cancel_and_badge(project, app, tmp_path, actiondraw_window):
    from datetime import datetime
    pm, tabs, tasks, diagram = project
    pm._reminder_timer.stop()
    m = pm.mindmap
    node_id = thought(m, 'Prepare launch checklist', 'Discuss the release timeline')
    m.toggleBookmark(node_id)
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(message.toString() for message in messages))
    window = engine.rootObjects()[0]
    window.setWidth(1280)
    window.show()
    window.findChild(QObject, "reminderOverview").setProperty("selectedDate", "")
    pm.showMindmap()
    QTest.qWait(100)

    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find(child, name)
            if found is not None:
                return found

    try:
        weekday = (datetime.now().weekday() + 1) % 7
        node = find(window.contentItem(), 'mindmapNode_' + node_id)
        QTest.mouseClick(window, Qt.RightButton, Qt.NoModifier,
                         node.mapToScene(node.boundingRect().center()).toPoint())
        QTest.qWait(30)
        node_menu = window.findChild(QObject, 'mindmapNodeMenu')
        assert node_menu.property('visible')
        menu = window.findChild(QObject, 'mindmapAddToPlanMenu')
        QMetaObject.invokeMethod(menu, 'open')
        QTest.qWait(30)
        assert menu.property('visible')
        window.grabWindow().save(str(tmp_path / 'weekday-menu.png'))
        QMetaObject.invokeMethod(menu, 'close')
        QMetaObject.invokeMethod(node_menu, 'close')
        for day in range(7):
            menu = window.findChild(QObject, 'mindmapAddToPlanMenu')
            action = find(menu.property('contentItem'), 'mindmapAddToWeekday_' + str(day))
            assert action is not None
            assert action.property('text') == m.planWeekdayOptions[day]['label']
        action = find(menu.property('contentItem'), 'mindmapAddToWeekday_' + str(weekday))
        QMetaObject.invokeMethod(action, 'triggered')
        QTest.qWait(50)
        assert node_id in m.plan_schedules
        badge = find(window.contentItem(), 'mindmapPlanBadge_' + node_id)
        assert badge and badge.isVisible()
        label = find(window.contentItem(), 'mindmapNodeText_' + node_id)
        assert badge.x() + badge.width() <= label.x()
        opener = find(window.contentItem(), 'openPlanningMonth')
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         opener.mapToScene(opener.boundingRect().center()).toPoint())
        QTest.qWait(50)
        row = find(window.contentItem(), 'reminderRow_plan_' + node_id)
        assert row and row.isVisible()
        actions = find(window.contentItem(), 'reminderActions_plan_' + node_id)
        QMetaObject.invokeMethod(actions, 'clicked')
        QTest.qWait(30)
        edit = find(window.contentItem(), 'editReminder_plan_' + node_id)
        assert edit.property('text') == 'Reschedule'
        QMetaObject.invokeMethod(edit, 'triggered')
        QTest.qWait(30)
        menu = row.findChild(QObject, 'reschedulePlanMenu_' + node_id)
        assert menu and menu.property('visible')
        next_day = (weekday + 1) % 7
        target = find(menu.property('contentItem'), 'reschedulePlanWeekday_' + node_id + '_' + str(next_day))
        assert target is not None
        QMetaObject.invokeMethod(target, 'triggered')
        QTest.qWait(30)
        assert datetime.fromtimestamp(m.plan_schedules[node_id]['at']).weekday() == next_day
        # A pending schedule and an ordinary reminder remain independently actionable.
        m.set_reminder(node_id, time.time() + 86400, False)
        m.addSelectedToPlan(10)
        QTest.qWait(50)
        assert m.planData(node_id)['planState'] == 'combined'
        window.grabWindow().save(str(tmp_path / 'weekday-planning.png'))
        QMetaObject.invokeMethod(find(window.contentItem(), 'reminderActions_plan_' + node_id), 'clicked')
        QTest.qWait(30)
        cancel = find(window.contentItem(), 'clearReminder_plan_' + node_id)
        QMetaObject.invokeMethod(cancel, 'triggered')
        QTest.qWait(30)
        assert node_id not in m.plan_schedules
        assert node_id in m.reminders
        assert m._kanban[node_id]['status'] == 'in_progress'
        assert not warnings
    finally:
        window.close()


def test_plan_encrypted_project_roundtrip_and_persisted_delivery(project, tmp_path, monkeypatch):
    pm, tabs, _, _ = project
    m = pm.mindmap
    node_id = thought(m, 'Saved scheduled task')
    linked = next(iter(m.links))
    m._set_selection([node_id, linked])
    m.scheduleSelectedToWeekday(0)
    m.addSelectedToReady()
    credentials = EncryptionCredentials(passphrase='weekday-plan-test')
    monkeypatch.setattr(pm, '_prompt_encryption_credentials', lambda *args: credentials)
    monkeypatch.setattr(pm, '_publishReminderNotification', lambda *args, **kwargs: None)
    path = tmp_path / 'weekday.progress'
    expected = m.to_dict()
    tab_added = tabs.getAllTabs()[0].kanban_added_at
    assert pm.saveProject(str(path))
    m.cancelPlanSchedule(node_id)
    pm.loadProject(str(path))
    assert m.plan_schedules == expected['plan_schedules']
    assert m._kanban == expected['kanban']
    assert tabs.getAllTabs()[0].kanban_added_at == tab_added
    due_at = m.plan_schedules[node_id]['at']
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: due_at + 10)
    pm._checkPlanSchedules()
    saved = decrypt_project_data(json.loads(path.read_text()), credentials)
    assert saved['mindmap']['plan_schedules'] == {}
    assert saved['mindmap']['kanban'][node_id]['status'] == 'ready'
    assert saved['tabs'][0]['kanban_status'] == 'ready'
    pm.loadProject(str(path))
    assert not m.plan_schedules


def test_scheduled_node_goal_preserves_branch_history_and_dates(project, tmp_path, monkeypatch):
    pm, tabs, _, _ = project
    m = pm.mindmap
    parent = thought(m, 'Parent')
    node = thought(m, 'Scheduled', 'Keep notes')
    child = thought(m, 'Child')
    m.select(node)
    m.toggleFold()
    count = len(list(m.map.walk()))
    current = tabs.getCurrentTabData().id
    pm.showMindmap()
    # Creation targets the captured node even after selection changes.
    m.select(child)
    goal = m.createScheduledGoalFromNode(node, '2032-02-29', '2032-03-02')
    assert goal and m.links[node] == goal
    assert m.map.find(node).parent.id == parent
    assert m.map.find(node).note == 'Keep notes'
    assert m.map.find(node).folded
    assert m.map.find(child).parent.id == node
    assert len(list(m.map.walk())) == count
    assert pm.mindmapVisible and tabs.getCurrentTabData().id == current
    assert pm.hasUnsavedChanges()
    scheduled = tabs.scheduledGoals
    assert scheduled[0]['id'] == goal
    m.undo()
    assert node not in m.links and tabs.scheduledGoals == scheduled
    m.redo()
    assert m.links[node] == goal and tabs.scheduledGoals == scheduled
    assert len(list(m.map.walk())) == count
    monkeypatch.setattr(ProjectManager, '_prompt_encryption_credentials',
                        lambda *args: EncryptionCredentials(passphrase='test-passphrase'))
    path = tmp_path / 'scheduled-node.progress'
    assert pm.saveProject(str(path))
    tabs.clearGoalRange(goal)
    pm.loadProject(str(path))
    assert tabs.scheduledGoals == scheduled
    assert pm.mindmap.links[node] == goal


def test_scheduled_node_goal_validation_is_non_mutating(project):
    m, tabs = project[0].mindmap, project[1]
    node = thought(m, 'Scheduled')
    before = m.to_dict()
    count = tabs.tabCount
    history = len(m._undo)
    for target, start, end in [
        (node, '2033-02-29', '2033-03-01'),
        (node, '2032-03-02', '2032-03-01'),
        (node, '', ''),
        ('missing', '2032-03-01', '2032-03-01'),
        (m.map.root.id, '2032-03-01', '2032-03-01'),
        (next(iter(m.links)), '2032-03-01', '2032-03-01'),
    ]:
        assert not m.createScheduledGoalFromNode(target, start, end)
        assert m.to_dict() == before and tabs.tabCount == count
        assert len(m._undo) == history
    assert m.createScheduledGoalFromNode(node, '2032-03-01', '2032-03-01')
    assert not m.createScheduledGoalFromNode(node, '2032-03-01', '2032-03-01')
    assert tabs.tabCount == count + 1


@pytest.mark.parametrize('action_name', ['mindmapCreateScheduledGoal', 'mindmapContextCreateScheduledGoal'])
def test_qml_create_scheduled_node_goal(project, app, actiondraw_window, action_name):
    pm, tabs, tasks, diagram = project
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    m = pm.mindmap
    node = thought(m, 'Dated node')
    QTest.qWait(100)
    pane = window.findChild(QObject, 'mindmapPane')
    dialog = window.findChild(QObject, 'mindmapGoalRangeDialog')
    action = window.findChild(QObject, action_name)
    window.findChild(QObject, 'mindmapNodeMenu').setProperty('targetNodeId', node)
    count = tabs.tabCount

    def invoke(obj, method):
        assert QMetaObject.invokeMethod(obj, method)
        QTest.qWait(30)

    invoke(action, 'triggered')
    assert dialog.property('visible') and not pane.property('shortcutsEnabled')
    name = dialog.findChild(QObject, 'goalRangeName')
    assert name.property('text') == 'Dated node' and name.property('readOnly')
    start = dialog.findChild(QObject, 'goalRangeStart')
    end = dialog.findChild(QObject, 'goalRangeEnd')
    assert start.property('text') == end.property('text')
    assert start.property('activeFocus')
    invoke(dialog.findChild(QObject, 'cancelGoalRange'), 'clicked')
    assert tabs.tabCount == count and node not in m.links
    invoke(action, 'triggered')
    start.setProperty('text', '2032-02-29')
    end.setProperty('text', '2032-02-28')
    invoke(dialog.findChild(QObject, 'saveGoalRange'), 'clicked')
    assert dialog.property('visible') and tabs.tabCount == count
    assert dialog.findChild(QObject, 'goalRangeError').property('text')
    invoke(end, 'clicked')
    invoke(dialog.findChild(QObject, 'goalDateNextMonth'), 'clicked')
    def find_visual(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find_visual(child, name)
            if found is not None:
                return found
        return None

    invoke(find_visual(window.contentItem(), 'goalDateDay_2'), 'clicked')
    assert end.property('text') == '2032-03-02'
    QTest.keyClick(key_target(window), Qt.Key_Return)
    QTest.qWait(30)
    assert not dialog.property('visible') and pane.property('activeFocus')
    assert tabs.tabCount == count + 1 and pm.mindmapVisible
    assert tabs.scheduledGoals[0]['id'] == m.links[node]
    assert tabs.scheduledGoals[0]['startDate'] == '2032-02-29'
    assert tabs.scheduledGoals[0]['endDate'] == '2032-03-02'


@pytest.mark.parametrize('action_name', ['mindmapEditGoalRange', 'mindmapContextEditGoalRange'])
def test_qml_set_range_on_existing_goal(project, app, actiondraw_window, action_name):
    pm, tabs, tasks, diagram = project
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    m = pm.mindmap
    node = next(iter(m.links))
    goal_id = m.links[node]
    m.select(node)
    QTest.qWait(100)
    window.findChild(QObject, 'mindmapNodeMenu').setProperty('targetNodeId', node)
    action = window.findChild(QObject, action_name)
    dialog = window.findChild(QObject, 'mindmapGoalRangeDialog')
    count = tabs.tabCount

    def invoke(obj, method):
        assert QMetaObject.invokeMethod(obj, method)
        QTest.qWait(30)

    assert action.property('enabled')
    invoke(action, 'triggered')
    assert dialog.property('visible') and dialog.property('goalId') == goal_id
    assert dialog.findChild(QObject, 'goalRangeName').property('readOnly')
    start = dialog.findChild(QObject, 'goalRangeStart')
    end = dialog.findChild(QObject, 'goalRangeEnd')
    start.setProperty('text', '2032-02-29')
    end.setProperty('text', '2032-03-02')
    invoke(dialog.findChild(QObject, 'cancelGoalRange'), 'clicked')
    assert not tabs.scheduledGoals
    invoke(action, 'triggered')
    start.setProperty('text', '2032-02-29')
    end.setProperty('text', '2032-03-02')
    # Saving must retain the captured goal if the mindmap selection changes.
    m.select(m.map.root.id)
    invoke(dialog.findChild(QObject, 'saveGoalRange'), 'clicked')
    assert not dialog.property('visible')
    assert tabs.tabCount == count and m.links[node] == goal_id
    assert tabs.scheduledGoals[0]['id'] == goal_id
    assert tabs.scheduledGoals[0]['startDate'] == '2032-02-29'
    assert tabs.scheduledGoals[0]['endDate'] == '2032-03-02'
    assert pm.hasUnsavedChanges() and pm.mindmapVisible
    assert not action.property('enabled')
    m.select(node)
    invoke(action, 'triggered')
    assert start.property('text') == '2032-02-29'
    assert end.property('text') == '2032-03-02'
    end.setProperty('text', '2032-03-05')
    invoke(dialog.findChild(QObject, 'saveGoalRange'), 'clicked')
    assert tabs.scheduledGoals[0]['endDate'] == '2032-03-05'


def test_completion_checkbox_follows_immediate_parent(project):
    m = project[0].mindmap
    parent = m.map.root.add_child('Measured parent')
    child = parent.add_child('A sufficiently long child title')
    grandchild = child.add_child('Grandchild')
    outside = m.map.root.add_child('Outside')
    m.reconcile()

    def data(node):
        return next(n for n in m.nodes if n['id'] == node.id)

    plain_width = data(child)['width']
    assert not any(n['showCompletionCheckbox'] for n in m.nodes)
    m.toggleMeasureProgress(parent.id)
    assert data(child)['showCompletionCheckbox']
    assert data(child)['width'] == plain_width + 27
    assert not data(parent)['showCompletionCheckbox']
    assert not data(grandchild)['showCompletionCheckbox']
    m.toggleMeasureProgress(child.id)
    assert data(grandchild)['showCompletionCheckbox']
    m.select(child.id)
    m.toggleCompleted()
    m.moveNode(child.id, outside.id, 'child')
    assert not data(child)['showCompletionCheckbox'] and data(child)['completed']
    m.undo()
    assert data(child)['showCompletionCheckbox'] and data(child)['completed']
    m.redo()
    assert not data(child)['showCompletionCheckbox'] and data(child)['completed']
    m.toggleMeasureProgress(outside.id)
    assert data(child)['showCompletionCheckbox']
    m.toggleMeasureProgress(outside.id)
    assert not data(child)['showCompletionCheckbox'] and data(child)['completed']


def test_qml_conditional_completion_clicks(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    parent = next(iter(m.links))
    m.select(parent)
    child = thought(m, 'Child', '')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    warnings = []
    engine.warnings.connect(lambda messages: warnings.extend(x.toString() for x in messages))
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)

    def item(prefix):
        def find(node):
            if node.objectName() == prefix + child:
                return node
            for nested in node.childItems():
                found = find(nested)
                if found is not None:
                    return found
        return find(window.contentItem())

    def click(target):
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                         target.mapToScene(target.boundingRect().center()).toPoint())
        QTest.qWait(30)

    try:
        assert not item('mindmapComplete_').isVisible()
        assert not item('mindmapCompletedMark_').isVisible()
        m.select(parent)
        click(item('mindmapNodeText_'))
        assert m.selectedId == child and not m.selectedNode['completed']
        QTest.keyClick(key_target(window), Qt.Key_F4)
        QTest.qWait(30)
        assert item('mindmapCompletedMark_').isVisible()
        assert not item('mindmapComplete_').isVisible()
        m.select(parent)
        click(item('mindmapCompletedMark_'))
        assert m.selectedId == child and m.selectedNode['completed']
        mark = item('mindmapCompletedMark_')
        assert mark.x() + mark.width() <= item('mindmapNodeText_').x()
        m.toggleMeasureProgress(parent)
        QTest.qWait(30)
        assert item('mindmapComplete_').isVisible()
        assert not item('mindmapCompletedMark_').isVisible()
        click(item('mindmapComplete_'))
        assert not m.selectedNode['completed']
        click(item('mindmapComplete_'))
        assert m.selectedNode['completed']
        assert next(n for n in m.nodes if n['id'] == parent)['progressPercent'] == 100
        m.toggleMeasureProgress(parent)
        QTest.qWait(30)
        assert not item('mindmapComplete_').isVisible()
        assert item('mindmapCompletedMark_').isVisible()
        assert not warnings, warnings
    finally:
        window.close()


@pytest.mark.parametrize('start', ['2026-03-28T12:00:00', '2026-10-24T12:00:00'])
@pytest.mark.parametrize('minutes', [10, 20, 60, 1440, 2880, 10080])
def test_quick_reminder_elapsed_time_across_dst(project, monkeypatch, start, minutes):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    pm = project[0]
    m = pm.mindmap
    node_id = thought(m)
    now = datetime.fromisoformat(start).replace(tzinfo=ZoneInfo('Europe/Oslo')).timestamp()
    monkeypatch.setattr('task_model.time.time', lambda: now)
    assert pm.setMindmapReminderIn(node_id, minutes)
    assert m.reminders[node_id] == {'at': now + minutes * 60, 'send_notification': False}
    m.set_reminder(node_id, now + 60, True)
    assert pm.setMindmapReminderIn(node_id, minutes)
    assert m.reminders[node_id] == {'at': now + minutes * 60, 'send_notification': True}
    before = m.to_dict()
    assert not pm.setMindmapReminderIn(node_id, 0)
    assert not pm.setMindmapReminderIn('missing', minutes)
    assert m.to_dict() == before


def test_plan_calendar_entry_survives_delivery_board_removal_and_reload(project, monkeypatch):
    from datetime import datetime
    pm, tabs, _, _ = project
    m = pm.mindmap
    now = [datetime(2026, 10, 4, 12).timestamp()]
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: now[0])
    node = thought(m, 'Remember the plan')
    m.scheduleSelectedToWeekday(0)
    assert m.plannedGoals[0]['startDate'] == '2026-10-05'
    now[0] = datetime(2026, 10, 6, 12).timestamp()
    monkeypatch.setattr(pm, '_publishReminderNotification', lambda *a, **k: None)
    pm._checkPlanSchedules()
    assert node not in m.plan_schedules
    assert m.plannedGoals[0]['startDate'] == m.plannedGoals[0]['endDate'] == '2026-10-05'
    assert pm.removeKanbanItem('node:' + node)
    restored = MindMapController(tabs)
    restored.load(m.to_dict())
    assert restored.plannedGoals == m.plannedGoals
    restored.select(node)
    restored.deleteSelected()
    assert not restored.plannedGoals
    restored.undo()
    assert restored.plannedGoals == m.plannedGoals


def test_add_to_plan_creates_single_day_calendar_range(project, monkeypatch):
    from datetime import datetime
    m = project[0].mindmap
    monkeypatch.setattr('actiondraw.mindmap.time.time', lambda: datetime(2026, 10, 18, 12).timestamp())
    node = thought(m)
    assert m.addSelectedToReady()
    assert m.plan_ranges[node] == {'startDate': '2026-10-18', 'endDate': '2026-10-18'}
    assert m.setGoalRange('plan:' + node, '2026-10-18', '2026-10-20')
    assert not m.setGoalRange('plan:' + node, '2026-10-20', '2026-10-18')


def test_calendar_date_filter_keeps_matching_branches_and_ancestors(project):
    m = project[0].mindmap
    tabs = project[1]
    parent = m.map.root.add_child('Context')
    planned = parent.add_child('Planned')
    child = planned.add_child('Child')
    unrelated = parent.add_child('Unrelated')
    goal = next(iter(m.links))
    goal_child = m.map.find(goal).add_child('Goal child')
    m.setGoalRange('plan:' + planned.id, '2026-10-18', '2026-10-18')
    tabs.setGoalRange(m.links[goal], '2026-10-17', '2026-10-19')
    m.select(unrelated.id)
    m.setDateFilter('2026-10-18')
    visible = {n['id'] for n in m.nodes}
    assert {parent.id, planned.id, child.id, goal, goal_child.id} <= visible
    assert unrelated.id not in visible
    assert m.selectedId in visible
    m.setDateFilter('2026-10-20')
    assert {n['id'] for n in m.nodes} == {'calendar-day:2026-10-20'}
    m.setDateFilter('')
    assert unrelated.id in {n['id'] for n in m.nodes}


@pytest.mark.parametrize('key', [Qt.Key_Tab, Qt.Key_Return, Qt.Key_Enter])
@pytest.mark.parametrize('target', ['root', 'context', 'planned', 'child', 'grandchild'])
def test_calendar_filtered_node_creation_edits_new_node(
        project, actiondraw_window, key, target):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    context = m.map.root.add_child('Context')
    planned = context.add_child('Planned')
    child = planned.add_child('Child')
    grandchild = child.add_child('Grandchild')
    unrelated = m.map.root.add_child('Unrelated')
    planned.folded = True
    m.setGoalRange('plan:' + planned.id, '2032-02-28', '2032-02-28')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    m.setDateFilter('2032-02-28')
    selected = {'root': m.map.root, 'context': context, 'planned': planned,
                'child': child, 'grandchild': grandchild}[target]
    m.select(selected.id)
    pane = window.findChild(QObject, 'mindmapPane')
    pane.forceActiveFocus()
    before = {node.id: node.text for node in m.map.walk()}

    QTest.keyClick(key_target(window), key)

    created_ids = {node.id for node in m.map.walk()} - before.keys()
    assert len(created_ids) == 1
    created = created_ids.pop()
    assert m.selectedId == created
    assert created in {node['id'] for node in m.nodes}
    editor = native_editor(window)
    title = native_editor(window).title
    assert editor.property('visible')
    assert title.selectedText() == 'New thought'
    for character in 'new idea':
        QTest.keyClick(key_target(window), Qt.Key(ord(character.upper())))
    QTest.keyClick(key_target(window), Qt.Key_Return, Qt.ControlModifier)
    assert not editor.property('visible')
    assert m.map.find(created).text == 'new idea'
    assert all(m.map.find(node_id).text == text for node_id, text in before.items())
    # Children of a matching activity already belong to the day view.
    inside_day_branch = target in {'root', 'child', 'grandchild'} or (
        target == 'planned' and key == Qt.Key_Tab)
    assert bool(m.dateFilter) == inside_day_branch
    if inside_day_branch:
        assert m.dateFilter == '2032-02-28'
        visible = {node['id'] for node in m.nodes}
        assert {planned.id, child.id, grandchild.id, created} <= visible
        assert unrelated.id not in visible
    assert created not in m.plan_ranges
    if target == 'root':
        assert m.links[created] in {g['id'] for g in tabs.scheduledGoals
                                    if g['startDate'] == g['endDate'] == '2032-02-28'}


def test_calendar_selection_filters_map_in_qml(project, actiondraw_window):
    from datetime import datetime
    pm, tabs, tasks, diagram = project
    node = thought(pm.mindmap)
    selected = pm.mindmap.selectedId
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    overview = window.findChild(QObject, 'reminderOverview')
    # The agenda opens on today without hiding unscheduled work or changing selection.
    today = overview.property('selectedDate')
    assert today == datetime.now().date().isoformat()
    assert pm.mindmap.dateFilter == ''
    assert pm.mindmap.selectedId == selected
    assert node in {entry['id'] for entry in pm.mindmap.nodes}
    calendar = window.findChild(QObject, 'reminderCalendar')
    # Clicking today's already-selected cell must activate filtering too.
    calendar.dateSelected.emit(today)
    assert pm.mindmap.dateFilter == today
    assert node not in {entry['id'] for entry in pm.mindmap.nodes}
    calendar.dateSelected.emit('')
    assert pm.mindmap.dateFilter == ''
    assert node in {entry['id'] for entry in pm.mindmap.nodes}


def test_calendar_filter_reveals_folded_goal_and_children_without_changing_folds(project):
    m = project[0].mindmap
    parent = m.map.root.add_child('Collapsed branch')
    goal = parent.add_child('Planned goal')
    child = goal.add_child('Related child')
    m.setGoalRange('plan:' + goal.id, '2026-10-18', '2026-10-18')
    parent.folded = goal.folded = m.map.root.folded = True
    m.setDateFilter('2026-10-18')
    assert {goal.id, child.id} <= {n['id'] for n in m.nodes}
    assert not any(n['folded'] for n in m.nodes)
    assert parent.folded and goal.folded and m.map.root.folded
    m.setDateFilter('')
    assert {n['id'] for n in m.nodes} == {m.map.root.id}


def test_calendar_filter_reveals_goal_outside_tab_scope_and_priority_filter(project):
    m = project[0].mindmap
    low, high = filter_tabs(project, [0, 10])
    tabs = project[1]
    tabs.setGoalRange(m.links[low.id], '2026-10-18', '2026-10-18')
    m.set_scope(m.links[high.id])
    m.setPriorityFilter(0)
    resets = []
    m.resetView.connect(lambda: resets.append(True))
    m.setDateFilter('2026-10-18')
    assert not m.tabScoped
    assert low.id in {n['id'] for n in m.nodes}
    assert high.id not in {n['id'] for n in m.nodes}
    assert resets


def test_calendar_filter_matches_pending_plan_even_with_another_retained_range(project):
    from datetime import datetime
    m = project[0].mindmap
    node = thought(m)
    m.setGoalRange('plan:' + node, '2026-10-18', '2026-10-18')
    m.plan_schedules[node] = {'at': datetime(2026, 10, 19, 8).timestamp()}
    m.setDateFilter('2026-10-19')
    assert node in {n['id'] for n in m.nodes}


def test_calendar_activity_complete_branch_and_navigation(project):
    m = project[0].mindmap
    parent = m.map.root.add_child('Context')
    activity = parent.add_child('Activity')
    child = activity.add_child('Unscheduled')
    grandchild = child.add_child('Deep child')
    unrelated = parent.add_child('Other')
    parent.folded = activity.folded = child.folded = True
    m.setGoalRange('plan:' + activity.id, '2032-02-28', '2032-02-28')
    m.setDateFilter('2032-02-28')
    m.setActivityFilter('plan:' + activity.id)
    assert m.dateFilter == ''
    assert m.activityFilter == 'plan:' + activity.id
    assert m.selectedId == activity.id
    assert {n['id'] for n in m.nodes} == {
        activity.id, child.id, grandchild.id}
    assert parent.folded and activity.folded and child.folded
    # Selection changes neither the calendar scope nor the saved folds.
    before = m.scene
    m.select(grandchild.id)
    assert m.calendarFilterActive
    assert m.selectedId == grandchild.id
    assert m.scene == before
    assert unrelated.id not in {n['id'] for n in m.nodes}
    assert parent.folded and activity.folded and child.folded
    m.setDateFilter('2032-02-28')
    assert m.calendarFilterActive and not m.activityFilter


@pytest.mark.parametrize('action', ['search', 'reminder', 'scope', 'tab'])
def test_calendar_external_navigation_clears_filter(project, action):
    pm, tabs, _, _ = project
    m = pm.mindmap
    activity = m.map.root.add_child('Activity')
    child = activity.add_child('Child')
    m.setActivityFilter('plan:' + activity.id)
    if action == 'same':
        m.select(activity.id)
    elif action in ('toggle', 'range'):
        m.select(child.id, action)
    elif action == 'arrow':
        m.navigate('right')
    elif action == 'search':
        m.searchText('Child')
    elif action == 'reminder':
        m.reveal_reminder(child.id)
    elif action == 'scope':
        m.set_scope()
    else:
        pm.switchTab(tabs.currentTabIndex)
    assert not m.calendarFilterActive
    assert m.selectedId in {n['id'] for n in m.nodes}


def test_calendar_activity_transient_and_deleted_target(project):
    m = project[0].mindmap
    activity = m.map.root.add_child('Activity')
    m.setActivityFilter('plan:' + activity.id)
    with m.independent_view():
        assert not m.calendarFilterActive
    assert m.activityFilter == 'plan:' + activity.id
    m.editSelected('Renamed activity', '')
    assert m.calendarFilterText == 'Activity: Renamed activity'
    assert m.calendarFilterActive
    with m.independent_view(activity.id):
        m.deleteSelected()
    assert not m.calendarFilterActive
    m.setDateFilter('2032-02-28')
    payload = m.to_dict()
    m.load(payload)
    assert not m.calendarFilterActive


def test_calendar_activity_qml_lifecycle(project, actiondraw_window, app):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    activity = m.map.root.add_child('Activity')
    child = activity.add_child('Child')
    m.setGoalRange('plan:' + activity.id, '2032-02-28', '2032-02-28')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    overview = window.findChild(QObject, 'reminderOverview')
    calendar = window.findChild(QObject, 'reminderCalendar')
    calendar.dateSelected.emit('2032-02-28')
    calendar.activityRequested.emit('plan:' + activity.id, 100, 100)
    app.processEvents()
    assert m.activityFilter == 'plan:' + activity.id
    assert child.id in {n['id'] for n in m.nodes}
    card = overview.findChild(QObject, 'calendarActivityCard')
    assert not card.property('visible')
    assert m.calendarFilterActive
    indicator = window.findChild(QObject, 'mindmapCalendarFilter')
    assert indicator.property('visible')
    clear = window.findChild(QObject, 'mindmapClearCalendarFilter')
    clear.clicked.emit()
    assert not m.calendarFilterActive
    assert overview.property('selectedDate') == '2032-02-28'
    calendar.dateSelected.emit('2032-02-28')
    assert m.dateFilter == '2032-02-28'
    before = m.scene
    m.select(child.id)
    assert m.dateFilter == '2032-02-28'
    assert m.scene == before
    m.editSelected('Renamed child', '')
    assert m.dateFilter == '2032-02-28'
    assert overview.property('selectedDate') == '2032-02-28'


@pytest.mark.parametrize('filter_kind', ['day', 'activity'])
@pytest.mark.parametrize('action', ['same', 'toggle', 'range', 'arrow'])
def test_calendar_map_navigation_preserves_scope(project, filter_kind, action):
    m = project[0].mindmap
    parent = m.map.root.add_child('Context')
    activity = parent.add_child('Activity')
    child = activity.add_child('Child')
    other = m.map.root.add_child('Other')
    m.setGoalRange('plan:' + activity.id, '2032-02-28', '2032-02-28')
    activity.folded = True
    m.setActivityFilter('plan:' + activity.id)
    if filter_kind == 'day':
        m.setDateFilter('2032-02-28')
    before = m.scene
    if action == 'arrow':
        positions = {n['id']: n['x'] for n in m.nodes}
        m.navigate('right' if positions[child.id] > positions[activity.id] else 'left')
        assert m.selectedId == child.id
    else:
        m.select(activity.id if action == 'same' else child.id,
                 'replace' if action == 'same' else action)
    assert m.calendarFilterActive
    assert m.scene == before
    assert activity.folded
    assert other.id not in {n['id'] for n in m.nodes}


@pytest.mark.parametrize('scheduled', [False, True])
def test_linked_rename_history_preserves_goal_content(project, scheduled):
    pm, tabs, _, _ = project
    m = pm.mindmap
    node = next(iter(m.links))
    goal = m.links[node]
    if scheduled:
        tabs.setGoalRange(goal, '2032-02-28', '2032-03-02')
        m.setActivityFilter(goal)
    m.select(node)
    assert m.editNode(node, '  Renamed goal  ', 'Updated notes')
    assert tabs.getTabSummary(tabs.goalIndex(goal))['name'] == 'Renamed goal'
    assert m.selectedNode['text'] == 'Renamed goal'
    before = m.to_dict()
    assert not m.editNode(node, '  ', 'Rejected notes')
    assert m.to_dict() == before
    tabs.getAllTabs()[0].markdown_tabs = [{'name': 'Later', 'text': 'Keep me'}]
    m.undo()
    assert m.map.find(node).text == 'Main'
    assert tabs.getTabSummary(tabs.goalIndex(goal))['name'] == 'Main'
    m.redo()
    assert m.map.find(node).text == 'Renamed goal'
    assert m.map.find(node).note == 'Updated notes'
    assert tabs.getAllTabs()[0].markdown_tabs == [{'name': 'Later', 'text': 'Keep me'}]
    if scheduled:
        assert tabs.scheduledGoals[0]['name'] == 'Renamed goal'
        assert tabs.scheduledGoals[0]['startDate'] == '2032-02-28'


@pytest.mark.parametrize('linked', [False, True])
@pytest.mark.parametrize('references', [False, True])
def test_delete_calendar_activity_root_and_history(project, linked, references):
    pm, tabs, _, _ = project
    m = pm.mindmap
    if linked:
        goal = tabs.createScheduledGoal('Activity', '2032-02-28', '2032-03-02')
        node = next(key for key, value in m.links.items() if value == goal)
    else:
        node = thought(m, 'Activity')
        goal = 'plan:' + node
        m.setGoalRange(goal, '2032-02-28', '2032-03-02')
    child = m.map.find(node).add_child('Child').id
    if references:
        other = next(iter(m.links.values()))
        assert m.addTabReference(m.map.root.id, other)
    before = m.to_dict()
    m.setActivityFilter(goal)
    m.deleteSelected()
    assert m.map.find(node) is None and m.map.find(child) is None
    assert m.activityFilter == ''
    assert m.selectedId == m.map.root.id
    assert goal not in {g['id'] for g in tabs.scheduledGoals + m.plannedGoals}
    m.undo()
    assert m.to_dict() == before
    assert goal in {g['id'] for g in tabs.scheduledGoals + m.plannedGoals}
    m.redo()
    assert m.map.find(node) is None


@pytest.mark.parametrize('via_reference', [False, True])
def test_qml_calendar_linked_title_editor(project, app, actiondraw_window, via_reference):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    goal = tabs.createScheduledGoal('Activity', '2032-02-28', '2032-03-02')
    pm.showMindmap()
    engine = actiondraw_window(diagram, tasks, tab_model=tabs, project_manager=pm)
    window = engine.rootObjects()[0]
    if via_reference:
        assert m.addTabReference(m.map.root.id, goal)
    else:
        m.setActivityFilter(goal)
    QTest.qWait(50)
    pane = window.findChild(QObject, 'mindmapPane')
    assert QMetaObject.invokeMethod(pane, 'editNode', Q_ARG('QVariant', False))
    title = native_editor(window).title
    assert not title.property('readOnly')
    title.setText('Edited in mindmap')
    QTest.keyClick(key_target(window), Qt.Key_Return, Qt.ControlModifier)
    assert tabs.scheduledGoals[0]['name'] == 'Edited in mindmap'
    m.undo()
    assert tabs.scheduledGoals[0]['name'] == 'Activity'
    QTest.keyClick(key_target(window), Qt.Key_Delete)
    if via_reference:
        assert tabs.scheduledGoals[0]['id'] == goal
        assert not m.references
    else:
        assert not tabs.scheduledGoals
    m.undo()
    assert tabs.scheduledGoals[0]['id'] == goal
    window.close()


def test_qml_node_delete_button_and_undo(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    branch = m.map.root.add_child('Branch deletion target', side='right')
    child = branch.add_child('Child')
    neighbor = m.map.root.add_child('Neighbor', side='right')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.setWidth(1300)
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')

    def find(item, name):
        if item.objectName() == name:
            return item
        for nested in item.childItems():
            result = find(nested, name)
            if result is not None:
                return result

    button = find(window.contentItem(), 'mindmapDeleteNode')
    assert not button.isVisible()  # The map root cannot be deleted.
    m.select(branch.id)
    pane.setProperty('zoom', 0.8)
    pane.setProperty('panX', -140)
    pane.setProperty('panY', 50)
    QTest.qWait(40)
    assert button.isVisible()
    node = find(window.contentItem(), 'mindmapNode_' + branch.id)
    assert button.mapToScene(button.boundingRect().topLeft()).x() > node.mapToScene(node.boundingRect().topRight()).x()
    QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier,
                     button.mapToScene(button.boundingRect().center()).toPoint())
    QTest.qWait(40)
    assert m.map.find(branch.id) is None
    assert m.map.find(child.id) is None
    assert m.map.find(neighbor.id) is not None
    assert not button.isVisible()
    m.undo()
    assert m.map.find(branch.id) is not None
    assert m.map.find(child.id) is not None
    window.close()


@pytest.mark.parametrize('kind,duration,surface', [('node', 0, 'week'), ('node', 3, 'week'), ('goal', 0, 'week'), ('goal', 3, 'week'), ('reference', 3, 'week'), ('node', 3, 'month')])
@pytest.mark.parametrize('outcome', ['save', 'escape', 'outside', 'ungrab'])
def test_qml_node_calendar_drop(project, app, actiondraw_window, kind, duration, surface, outcome):
    from datetime import date, timedelta
    from test_reminder_calendar import find
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    goal_node = m.map.find(next(iter(m.links)))
    node = goal_node.add_child('Calendar activity') if kind == 'node' else goal_node
    if kind == 'reference':
        holder = m.map.root.add_child('Reference holder')
        assert m.addTabReference(holder.id, m.links[goal_node.id])
        node = m._find(m.selectedId)
    node_id = node.id
    activity_id = m.calendarActivityId(node_id)
    model = m if kind == 'node' else tabs
    if duration:
        assert model.setGoalRange(activity_id, '2032-02-01', '2032-02-04')
    before_parent = node.parent.id
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(120)
    pane = window.findChild(QObject, 'mindmapPane')
    pane.setProperty('zoom', 0.65)
    layout_node = m._find(node_id)
    pane.setProperty('panX', 40 - m._layout()[layout_node].x * 0.65)
    pane.setProperty('panY', 20 - m._layout()[layout_node].y * 0.65)
    QTest.qWait(30)
    overview = window.findChild(QObject, 'reminderOverview')
    day = overview.property('weekStart')
    target = find(window, 'weekDay_' + day)
    end = target.mapToScene(target.boundingRect().center()).toPoint()
    item = find(window, 'mindmapNode_' + node_id)
    area = find(window, 'mindmapNodeMouse_' + node_id)
    start = item.mapToScene(item.boundingRect().center()).toPoint()
    before = model.plannedGoals if kind == 'node' else tabs.scheduledGoals
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(window, start + QPoint(0, -16), 30)
    if surface == 'month':
        # Open while the source owns the grab, then exercise month hit testing.
        overview.openPlanning()
        QTest.qWait(50)
        target = find(window, 'reminderDay_' + day)
        end = target.mapToScene(QPoint(20, 10)).toPoint()
    QTest.mouseMove(window, end, 30)
    assert (model.plannedGoals if kind == 'node' else tabs.scheduledGoals) == before
    if outcome == 'escape':
        QTest.keyClick(key_target(window), Qt.Key_Escape)
    elif outcome == 'outside':
        end = QPoint(1, 1)
        QTest.mouseMove(window, end, 30)
    elif outcome == 'ungrab':
        area.ungrabMouse()
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, end)
    QTest.qWait(40)
    assert m._find(node_id).parent.id == before_parent
    if outcome == 'save':
        activities = model.plannedGoals if kind == 'node' else tabs.scheduledGoals
        activity = next(g for g in activities if g['id'] == activity_id)
        assert activity['startDate'] == day
        assert activity['endDate'] == (date.fromisoformat(day) + timedelta(days=duration)).isoformat()
        assert overview.property('selectedDate') == day
        if kind != 'node':
            assert not m.plan_ranges
        payload = m.to_dict()
        m.load(payload)
        assert m.to_dict()['plan_ranges'] == payload['plan_ranges']
    else:
        assert (model.plannedGoals if kind == 'node' else tabs.scheduledGoals) == before


def test_virtual_day_root_projection_navigation_and_persistence(project):
    m = project[0].mindmap
    context = m.map.root.add_child('Context', side='right')
    activity = context.add_child('Activity')
    child = activity.add_child('Child')
    other = context.add_child('Other')
    m.setGoalRange('plan:' + activity.id, '2032-02-28', '2032-02-29')
    before = copy.deepcopy(m.to_dict())
    m.setDateFilter('2032-02-28')
    root_id = 'calendar-day:2032-02-28'
    root = next(n for n in m.nodes if n['isVirtualDateRoot'])
    assert root['id'] == root_id and root['text'] == '2032-02-28'
    assert root['isViewRoot'] and not root['isTab']
    assert {n['id'] for n in m.nodes} == {root_id, context.id, activity.id, child.id}
    assert len(m.edges) == 3
    assert context.parent is m.map.root and other.parent is context
    m.select(root_id)
    assert m.selectedNode['isVirtualDateRoot']
    m.navigate('right')
    assert m.selectedId == context.id
    m.navigate('left')
    assert m.selectedId == root_id
    m.setDateFilter('2032-03-01')
    assert m.selectedId == 'calendar-day:2032-03-01'
    assert len(m.nodes) == 1 and not m.nodes[0]['hasChildren']
    assert m.to_dict() == before
    m.clearCalendarFilter()
    assert m.selectedId == m.map.root.id
    assert not any(n['isVirtualDateRoot'] for n in m.nodes)
    assert m.to_dict() == before


@pytest.mark.parametrize('creation', ['child', 'sibling', 'named'])
def test_virtual_day_root_creates_calendar_activity(project, creation):
    m, tabs = project[0].mindmap, project[1]
    m.setDateFilter('2032-02-29')
    root_id = 'calendar-day:2032-02-29'
    m.select(root_id)
    current = tabs.currentTabIndex
    count = tabs.tabCount
    if creation == 'named':
        assert not m.addChildNamed(root_id, ' ')
        assert m.addChildNamed(root_id, 'Day activity')
    else:
        assert m.addThought(creation == 'sibling')
        assert m.editNode(m.selectedId, 'Day activity', '')
    assert tabs.tabCount == count + 1 and tabs.currentTabIndex == current
    assert m.dateFilter == '2032-02-29'
    node = m.map.find(m.selectedId)
    assert node.parent is m.map.root and node.text == 'Day activity'
    goal = next(g for g in tabs.scheduledGoals if g['id'] == m.links[node.id])
    assert goal['name'] == 'Day activity'
    assert goal['startDate'] == goal['endDate'] == '2032-02-29'
    assert {n['id'] for n in m.nodes} == {root_id, node.id}
    saved = m.to_dict()
    assert 'calendar-day:' not in json.dumps(saved)
    restored, links = m.decode(saved)
    assert restored.find(node.id).parent is restored.root
    assert links[node.id] == goal['id']


def test_virtual_day_root_rejects_content_mutations(project):
    m = project[0].mindmap
    m.setDateFilter('2032-02-28')
    root_id = 'calendar-day:2032-02-28'
    m.select(root_id)
    before = copy.deepcopy(m.to_dict())
    assert not m.canCut and not m.canCreateTab
    assert not m.editNode(root_id, 'Renamed', 'Notes')
    assert not m.copySelected()
    assert not m.copyBranchAsText(root_id)
    assert not m.copyBranchAsOpml(root_id)
    QGuiApplication.clipboard().setText('Pasted')
    assert not m.pasteSelected()
    assert not m.setGoalRange(root_id, '2032-02-28', '2032-02-28')
    assert not m.createScheduledGoalFromNode(root_id, '2032-02-28', '2032-02-28')
    assert not m.setDeadline(root_id, 5)
    assert not m.deleteNode(root_id)
    m.deleteSelected()
    m.toggleBold()
    m.toggleCompleted()
    m.toggleBookmark(root_id)
    m.toggleMeasureProgress(root_id)
    m.cutSelected()
    m.moveNode(root_id, next(iter(m.links)), 'child')
    m.moveNode(next(iter(m.links)), root_id, 'child')
    assert not m.cutNodeIds
    assert m.to_dict() == before
    assert m.selectedId == root_id



@pytest.mark.parametrize('route', ['menu', 'button', 'context'])
def test_virtual_day_root_qml_child_creation(project, actiondraw_window, route):
    from test_reminder_calendar import find
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(100)
    m.setDateFilter('2032-02-29')
    m.select('calendar-day:2032-02-29')
    pane = find(window, 'mindmapPane')
    pane.forceActiveFocus()
    QTest.qWait(30)
    # Editing the date itself must never open the content editor.
    QTest.keyClick(key_target(window), Qt.Key_F2)
    editor = native_editor(window)
    assert not editor.property('visible')
    if route in ('menu', 'context'):
        if route == 'menu':
            assert QMetaObject.invokeMethod(find(window, 'mindmapActionsButton'), 'clicked')
        else:
            mouse = find(window, 'mindmapNodeMouse_calendar-day:2032-02-29')
            QTest.mouseClick(window, Qt.RightButton, Qt.NoModifier,
                             mouse.mapToScene(mouse.boundingRect().center()).toPoint())
            QTest.qWait(30)
        assert window.findChild(QObject, 'mindmapDateRootMenu').property('visible')
        assert not window.findChild(QObject, 'mindmapActionsMenu').property('visible')
        assert QMetaObject.invokeMethod(window.findChild(QObject, 'mindmapDateRootAddChild'), 'triggered')
    else:
        assert QMetaObject.invokeMethod(find(window, 'mindmapAddChild'), 'clicked')
    assert editor.property('visible')
    assert native_editor(window).title.selectedText() == 'New thought'
    assert tabs.tabCount == 2 and tabs.currentTabIndex == 0
    assert m.dateFilter == '2032-02-29'
    assert m.selectedId in m.links
    assert tabs.scheduledGoals[0]['startDate'] == tabs.scheduledGoals[0]['endDate'] == '2032-02-29'
    QMetaObject.invokeMethod(editor, 'reject')
    window.close()


@pytest.mark.parametrize('side', ['left', 'right'])
@pytest.mark.parametrize('zoom', [0.55, 1.0, 1.8])
def test_drop_gap_preview_commit_and_history(project, side, zoom):
    m = project[0].mindmap
    parent = m.map.root.add_child('Destination', side=side)
    a, b, c = [parent.add_child(t) for t in ('A', 'B', 'C')]
    leaf = c.add_child('Subtree')
    boxes = m._layout()
    x = boxes[a].x + boxes[a].width / 2
    y = (boxes[a].y + boxes[a].height + boxes[b].y) / 2
    before = m.to_dict()
    preview = m.resolveDropTarget(c.id, x, y, zoom, False, '', '')
    assert preview['targetId'] == b.id and preview['placement'] == 'before'
    assert preview['y'] == y
    assert m.to_dict() == before
    history = len(m._undo)
    m.moveNode(c.id, preview['targetId'], preview['placement'])
    assert parent.children == [a, c, b]
    assert c.children == [leaf] and c.side == side
    assert len(m._undo) == history + 1
    after = m.to_dict()
    m.undo()
    assert m.to_dict() == before
    m.redo()
    assert m.to_dict() == after


def test_drop_targets_boundaries_validation_and_cache(project, monkeypatch):
    m = project[0].mindmap
    parent = m.map.root.add_child('Parent', side='right')
    a, b, c = [parent.add_child(t) for t in ('A', 'B', 'C')]
    child = c.add_child('Child')
    boxes = m._layout()
    original = m._layout
    calls = []
    def layout(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(m, '_layout', layout)
    box = boxes[a]
    x = box.x + box.width / 2
    before = m.to_dict()
    assert m.resolveDropTarget(c.id, x, box.y - 12, 1, False, '', '')['placement'] == 'before'
    preview = m.resolveDropTarget(c.id, x, box.y + box.height * .5, 1, False, '', '')
    assert preview['placement'] == 'child'
    # Six screen pixels of hysteresis across the child/edge boundary.
    preview = m.resolveDropTarget(c.id, x, box.y + box.height * .75 + 3, 1, False, a.id, 'child')
    assert preview['placement'] == 'child'
    preview = m.resolveDropTarget(c.id, x, box.y + box.height * .75 + 7, 1, False, a.id, 'child')
    assert preview['placement'] == 'after'
    assert m.resolveDropTarget(c.id, x + 10000, box.y, 1, False, a.id, 'child') == {}
    assert len(calls) == 1
    m.sceneChanged.emit()
    m.resolveDropTarget(c.id, x, box.center_y, 1, False, '', '')
    assert len(calls) == 2
    for target, placement in [(child, 'child'), (c, 'child'), (m.view_root, 'before'), (b, 'after')]:
        m.moveNode(c.id, target.id, placement)
        assert m.to_dict() == before
    assert not m._undo
    a.folded = True
    m.moveNode(c.id, a.id, 'child')
    assert c.parent is a and not a.folded


@pytest.mark.parametrize('zoom,offset,placement', [(1.0, QPoint(0, 0), 'before'),
                                                  (0.55, QPoint(12, 3), 'before'),
                                                  (1.0, QPoint(15, 4), 'child')])
@pytest.mark.parametrize('outcome', ['drop', 'escape', 'lost-grab', 'outside'])
def test_qml_live_drop_preview(project, app, actiondraw_window, zoom, offset, placement, outcome):
    pm, tabs, tasks, diagram = project
    m = pm.mindmap
    parent = m.map.find(next(iter(m.links)))
    a, b, c = [parent.add_child(t) for t in ('Drop A', 'Drop B', 'Drop C')]
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.show()
    pm.showMindmap()
    QTest.qWait(150)
    pane = window.findChild(QObject, 'mindmapPane')
    pane.setProperty('zoom', zoom)
    pane.setProperty('panX', -m._layout()[a].x * zoom)
    pane.setProperty('panY', 0)
    QTest.qWait(30)
    def find(item, name):
        if item.objectName() == name:
            return item
        for child in item.childItems():
            found = find(child, name)
            if found is not None:
                return found
    def center(node):
        item = find(window.contentItem(), 'mindmapNode_' + node.id)
        return item.mapToScene(item.boundingRect().center()).toPoint()
    start = center(c) + offset
    destination = (center(a) + center(b)) / 2 if placement == 'before' else center(a)
    destination = QPoint(destination)
    before = m.to_dict()
    QTest.mousePress(window, Qt.LeftButton, Qt.NoModifier, start)
    QTest.mouseMove(window, start + QPoint(0, 15), 30)
    QTest.mouseMove(window, destination, 30)
    preview = pane.property('dropPreview')
    assert preview['placement'] == placement
    assert preview['targetId'] == (b.id if placement == 'before' else a.id)
    assert window.findChild(QObject, 'mindmapDropIndicator').property('visible')
    assert m.to_dict() == before
    if outcome == 'escape':
        QTest.keyClick(key_target(window), Qt.Key_Escape)
    elif outcome == 'lost-grab':
        find(window.contentItem(), 'mindmapNodeMouse_' + c.id).ungrabMouse()
    elif outcome == 'outside':
        destination = QPoint(1, 1)
        QTest.mouseMove(window, destination, 30)
        assert not window.findChild(QObject, 'mindmapDropIndicator').property('visible')
    QTest.mouseRelease(window, Qt.LeftButton, Qt.NoModifier, destination)
    QTest.qWait(50)
    cleared = pane.property('dropPreview')
    assert (cleared.toVariant() if hasattr(cleared, 'toVariant') else cleared) == {}
    if outcome != 'drop':
        assert m.to_dict() == before
    elif placement == 'before':
        assert parent.children == [a, c, b]
    else:
        assert c.parent is a
    window.close()


def test_drop_filtered_siblings_and_root_sides(project, monkeypatch):
    m = project[0].mindmap
    a, hidden, b, source = [m.map.root.add_child(t, side='right') for t in ('A', 'Hidden', 'B', 'Source')]
    source.side = 'left'
    boxes = m._layout()
    visible = {n: box for n, box in boxes.items() if n is not hidden}
    monkeypatch.setattr(m, '_layout', lambda *args, **kwargs: visible)
    x = boxes[b].x + boxes[b].width / 2
    y = (boxes[a].y + boxes[a].height + boxes[b].y) / 2
    preview = m.resolveDropTarget(source.id, x, y, 1, False, '', '')
    assert preview['targetId'] == b.id and preview['placement'] == 'before'
    m.moveNode(source.id, b.id, 'before')
    assert [n for n in m.map.root.children if n in (a, hidden, source, b)] == [a, hidden, source, b]
    assert all(n.side == 'right' for n in (a, hidden, source, b))


def test_drop_after_last_and_immediate_child_switch(project):
    m = project[0].mindmap
    parent = m.map.root.add_child('Parent')
    a, b, c = [parent.add_child(t) for t in ('A', 'B', 'C')]
    boxes = m._layout()
    box = boxes[c]
    preview = m.resolveDropTarget(a.id, box.x + box.width / 2, box.y + box.height + 12,
                                  1, False, '', '')
    assert preview['placement'] == 'after' and preview['targetId'] == c.id
    preview = m.resolveDropTarget(a.id, box.x + box.width / 2, box.y + box.height * .74,
                                  1, False, c.id, 'after')
    assert preview['placement'] == 'child'


def test_focus_window_keeps_its_branch_and_shares_edits(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    pm.showTabMindmap()
    main = pm.mindmap
    branch = main.view_root
    child = branch.add_child('Before')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    pm.showTabMindmap()
    QTest.qWait(50)
    button = window.findChild(QObject, 'mindmapFocusButton')
    assert button.property('visible')
    assert QMetaObject.invokeMethod(button, 'click')
    QTest.qWait(50)
    focus = window.findChild(QObject, 'mindmapFocusWindow')
    assert focus and focus.isVisible()
    pane = focus.findChild(QObject, 'focusedMindmapPane')
    view = pane.property('controller')
    assert view.view_root.id == branch.id
    assert not pane.findChild(QObject, 'mindmapFocusButton').property('visible')
    pm.showMindmap()
    main.select(main.map.root.id)
    view.select(child.id)
    view.editSelected('After', '')
    assert main.map.find(child.id).text == 'After'
    assert main.selectedId == main.map.root.id
    assert view.view_root.id == branch.id
    view.searchText('After')
    assert main.searchQuery == ''
    view.clearSearch()
    main.undo()
    assert view.map.find(child.id).text == 'Before'
    view.redo()
    assert main.map.find(child.id).text == 'After'
    pane.quickReminderRequested.emit(child.id, 10)
    assert main.reminderData(child.id)['reminderActive']
    main.load()
    QTest.qWait(20)
    assert window.findChild(QObject, 'mindmapFocusWindow') is None


def test_focus_windows_shortcuts_and_close(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    main = pm.mindmap
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    pm.showMindmap()
    QTest.qWait(50)
    button = window.findChild(QObject, 'mindmapFocusButton')
    for _ in range(2):
        assert QMetaObject.invokeMethod(button, 'click')
        QTest.qWait(40)
    first, second = window.findChildren(QObject, 'mindmapFocusWindow')
    first_pane, second_pane = [w.findChild(QObject, 'focusedMindmapPane') for w in (first, second)]
    first_view = first_pane.property('controller')
    second_view = second_pane.property('controller')
    second_pane.setProperty('zoom', 1.75)
    assert first_pane.property('zoom') != 1.75
    second_pane.forceActiveFocus()
    QTest.keyClick(second, Qt.Key_Tab)
    QTest.qWait(30)
    assert second_view.editorVisible
    editor = second_view.node_editor()
    editor.title.setText('Focused thought')
    editor.accept()
    QTest.qWait(30)
    node_id = second_view.selectedId
    assert main.map.find(node_id).text == 'Focused thought'
    assert first_view.selectedId == main.map.root.id
    assert any(node['id'] == node_id for node in first_pane.property('sceneNodes'))
    second.close()
    QTest.qWait(30)
    assert first.isVisible() and window.isVisible()
    first_view.select(node_id)
    first_view.createTabFromSelected()
    assert len(main.links) == tabs.tabCount == 2
    assert main.links[node_id] == tabs.getAllTabs()[-1].id
    window.forceCloseWithoutPrompt()
    QTest.qWait(30)
    assert window.findChild(QObject, 'mindmapFocusWindow') is None


def test_focus_window_closes_when_its_goal_is_removed(project, app, actiondraw_window):
    pm, tabs, tasks, diagram = project
    tabs.addTab('Other')
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    pm.showTabMindmap()
    QTest.qWait(50)
    assert QMetaObject.invokeMethod(window.findChild(QObject, 'mindmapFocusButton'), 'click')
    QTest.qWait(30)
    focus = window.findChild(QObject, 'mindmapFocusWindow')
    assert focus.isVisible()
    pm.switchTab(1)
    assert focus.title().startswith('Main')
    pm.removeTab(0)
    QTest.qWait(30)
    assert window.findChild(QObject, 'mindmapFocusWindow') is None
    assert window.isVisible()
