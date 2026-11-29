"""Daily agenda ranking, plot interaction, and project persistence."""

import json

import pytest
from PySide6.QtCore import QObject, QPoint, Qt
from PySide6.QtTest import QTest

from progress_crypto import EncryptionCredentials
from task_model import ProjectManager
from test_mindmap import project
from test_reminder_calendar import calendar_ui, find, reminder, value


DAY = '2032-02-28'
NEXT_DAY = '2032-02-29'


def ranked(pm, day=DAY):
    return [entry['id'] for entry in pm.dayPriorityEntries(day) if entry['rank']]


def test_move_and_clear_unique_ranks(project):
    pm, tabs, _, _ = project
    first, second, third = [tabs.createScheduledGoal(name, DAY, DAY) for name in ('A', 'B', 'C')]
    across = tabs.createScheduledGoal('Multi-day', DAY, NEXT_DAY)
    assert {entry['id'] for entry in pm.dayPriorityEntries(DAY)} == {first, second, third}
    assert not pm.setDayPriorityRank(DAY, across, 1)
    assert not pm.setDayPriorityRank(NEXT_DAY, first, 1)
    assert not pm.setDayPriorityRank(DAY, first, 3)
    assert pm.setDayPriorityRank(DAY, first, 1)
    assert pm.setDayPriorityRank(DAY, second, 2)
    assert pm.setDayPriorityRank(DAY, third, 2)
    assert ranked(pm) == [first, third, second]
    assert pm.setDayPriorityRank(DAY, first, 3)
    assert ranked(pm) == [third, second, first]
    assert pm.setDayPriorityRank(DAY, second, 0)
    assert [(entry['id'], entry['rank']) for entry in pm.dayPriorityEntries(DAY)] == [
        (third, 1), (first, 2), (second, 0)]
    assert pm.setDayPriorityPoint(DAY, second, 15, 8.0)
    assert not pm.setDayPriorityPoint(DAY, second, 0, 9.0)
    assert not pm.setDayPriorityPoint(DAY, second, 15, float('nan'))
    assert ranked(pm) == [third, first]
    changes = []
    pm.dayPrioritiesChanged.connect(lambda: changes.append(True))
    assert pm.applyDayPlotOrder(DAY)
    assert ranked(pm) == [second, third, first]
    assert not pm.applyDayPlotOrder(DAY)
    assert changes == [True]


def test_date_specific_values_roundtrip_and_legacy(project, monkeypatch, tmp_path):
    pm, tabs, _, _ = project
    monkeypatch.setattr(ProjectManager, '_prompt_encryption_credentials',
                        lambda *args: EncryptionCredentials(passphrase='day-priority-test'))
    goal = tabs.createScheduledGoal('Planned', DAY, DAY)
    node = pm.mindmap.map.root.add_child('Activity')
    activity = 'plan:' + node.id
    assert pm.mindmap.setGoalRange(activity, DAY, DAY)
    assert pm.setDayPriorityRank(DAY, activity, 1)
    assert pm.setDayPriorityRank(DAY, goal, 2)
    assert pm.setDayPriorityPoint(DAY, activity, 15, 7.8)
    assert pm.mindmap.setGoalRange(activity, NEXT_DAY, NEXT_DAY)
    assert ranked(pm) == [goal]
    assert ranked(pm, NEXT_DAY) == []
    assert pm.dayPriorityEntries(NEXT_DAY)[0]['minutes'] == 60
    assert pm.setDayPriorityPoint(NEXT_DAY, activity, 120, 5.0)
    assert pm.mindmap.setGoalRange(activity, DAY, DAY)
    assert ranked(pm) == [activity, goal]
    assert pm.dayPriorityEntries(DAY)[0]['minutes'] == 15
    assert pm.hasUnsavedChanges()

    path = tmp_path / 'priorities.progress'
    assert pm.saveProject(str(path))
    original = pm.dayPriorityEntries(DAY)
    pm.scrubProjectData()
    assert pm.dayPriorityEntries(DAY) == []
    pm.loadProject(str(path))
    assert pm.dayPriorityEntries(DAY) == original
    assert not pm.hasUnsavedChanges()
    assert pm.mindmap.setGoalRange(activity, NEXT_DAY, NEXT_DAY)
    assert pm.dayPriorityEntries(NEXT_DAY)[0]['minutes'] == 120
    assert pm.mindmap.setGoalRange(activity, DAY, DAY)

    payload = pm._build_project_data()
    payload.pop('day_priorities')
    legacy = tmp_path / 'legacy.progress'
    legacy.write_text(json.dumps(payload))
    pm.loadProject(str(legacy))
    assert ranked(pm) == []
    assert {entry['minutes'] for entry in pm.dayPriorityEntries(DAY)} == {60}


@pytest.mark.parametrize('surface', ['week', 'month'])
def test_day_agenda_and_plot(project, calendar_ui, app, surface):
    pm, tabs, _, _ = project
    root, _, overview, _, refresh, click = calendar_ui
    overview.setProperty('projectManager', pm)
    overview.setProperty('goalModel', tabs)
    overview.setProperty('planController', pm.mindmap)
    try:
        goal = tabs.createScheduledGoal('For today', DAY, DAY)
        across = tabs.createScheduledGoal('Multi-day', DAY, NEXT_DAY)
        next_day = tabs.createScheduledGoal('Tomorrow', NEXT_DAY, NEXT_DAY)
        activity = 'plan:' + pm.mindmap.map.root.add_child('Mindmap activity').id
        assert pm.mindmap.setGoalRange(activity, DAY, DAY)
        refresh([reminder(DAY + 'T18:00:00', 'standalone')])
        if surface == 'week':
            click('closePlanningMonth')
            overview.setProperty('weekStart', '2032-02-23')
            overview.selectDate(NEXT_DAY)
            click('weekAgenda_' + DAY)

        assert overview.property('agendaDate') == DAY
        assert find(root, 'dayPriorityRank_' + goal).isVisible()
        assert not find(root, 'dayPriorityRank_' + across).isVisible()
        assert find(root, 'reminderRow_standalone').isVisible()
        click('dayPriorityRank_' + goal)
        if surface == 'week':
            click('dayPriorityChoice_' + goal + '_1')
        else:
            QTest.keyClick(root, Qt.Key_Down)
            QTest.keyClick(root, Qt.Key_Return)
        QTest.qWait(50)
        assert ranked(pm) == [goal]
        combo = find(root, 'dayPriorityRank_' + goal)
        assert combo.property('displayText') == '#1'
        assert combo.property('currentIndex') == 1

        click('openDayPriorityPlot')
        plot = overview.findChild(QObject, 'dayPriorityPlot')
        assert plot.property('visible') and plot.property('day') == DAY
        assert {entry['id'] for entry in value(plot, 'entries')} == {goal, activity}
        picker = find(root, 'dayPriorityMinutes')
        click('dayPriorityEntry_' + activity)
        editor = picker.property('contentItem')
        editor.forceActiveFocus()
        QTest.keyClick(root, Qt.Key_A, Qt.ControlModifier)
        QTest.keyClick(root, Qt.Key_1)
        QTest.keyClick(root, Qt.Key_5)
        QTest.keyClick(root, Qt.Key_Return)
        assert next(entry for entry in pm.dayPriorityEntries(DAY) if entry['id'] == activity)['minutes'] == 15
        assert ranked(pm) == [goal]

        point = find(root, 'dayPriorityPlotPoint_' + activity)
        start = point.mapToScene(point.boundingRect().center()).toPoint()
        QTest.mousePress(root, Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(root, start + QPoint(12, -12), 25)
        QTest.mouseMove(root, start + QPoint(24, -36), 25)
        QTest.mouseRelease(root, Qt.LeftButton, Qt.NoModifier, start + QPoint(24, -36))
        edited = next(entry for entry in pm.dayPriorityEntries(DAY) if entry['id'] == activity)
        assert edited['minutes'] > 15 and edited['value'] > 1
        assert picker.property('value') == edited['minutes']
        assert find(root, 'dayPriorityValue').property('value') == round(edited['value'] * 10)
        assert ranked(pm) == [goal]
        click('applyDayPlotOrder')
        assert ranked(pm) == [activity, goal]
        assert ranked(pm, NEXT_DAY) == []

        assert tabs.setGoalRange(next_day, DAY, DAY)
        assert len(value(plot, 'entries')) == 3
        assert tabs.clearGoalRange(goal)
        assert {entry['id'] for entry in value(plot, 'entries')} == {next_day, activity}
        QTest.keyClick(root, Qt.Key_Escape)
        assert not plot.property('visible')
        assert overview.property('agendaDate') == DAY
        click('openDayPriorityPlot')
        assert plot.property('visible')
        pm.scrubProjectData()
        assert not plot.property('visible')
    finally:
        overview.setProperty('projectManager', None)
        overview.setProperty('goalModel', None)
        overview.setProperty('planController', None)
