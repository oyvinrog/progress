"""Compact planning stays bounded and independent of map navigation."""
import pytest
from PySide6.QtCore import QObject, QPointF, Qt
from PySide6.QtTest import QTest, QSignalSpy

from test_mindmap import project
from test_reminder_calendar import calendar_ui, find, reminder, value


def test_week_navigation_selection_agenda_and_updates(calendar_ui, app):
    root, _, overview, calendar, refresh, click = calendar_ui
    click('closePlanningMonth')
    assert not overview.property('planningOpen')
    overview.setProperty('weekStart', '2031-12-29')
    click('nextWeek')
    assert overview.property('weekStart') == '2032-01-05'
    click('previousWeek')
    assert overview.property('weekStart') == '2031-12-29'
    click('weekToday')
    assert overview.property('weekStart') == '2032-02-23'
    refresh([reminder('2032-02-28T18:00:00')])
    assert not overview.property('planningOpen')
    click('weekAgenda_2032-02-28')
    popup = overview.findChild(QObject, 'weekAgendaPopup')
    assert popup.property('visible')
    assert find(root, 'reminderRow_task').isVisible()
    click('reminderActions_task')
    click('editReminder_task')
    assert popup.property('visible')
    QTest.keyClick(root, Qt.Key_Escape)
    click('clearWeekDate')
    assert overview.property('selectedDate') == ''
    day = find(root, 'weekDay_2032-02-29')
    QTest.mouseClick(root, Qt.LeftButton, Qt.NoModifier, day.mapToScene(QPointF(day.width()/2, 10)).toPoint())
    assert overview.property('selectedDate') == '2032-02-29'
    click('openPlanningMonth')
    assert overview.property('planningOpen')
    assert calendar.property('displayedMonth') == 1
    click('closePlanningMonth')
    assert overview.property('selectedDate') == '2032-02-29'
    assert find(root, 'openPlanningMonth').hasActiveFocus()


@pytest.mark.parametrize('width,height', [(1200, 800), (600, 850), (1000, 420)])
def test_full_window_week_strip_preserves_map(project, actiondraw_window, app, tmp_path, width, height):
    pm, tabs, tasks, diagram = project
    engine = actiondraw_window(diagram, tasks, pm, tab_model=tabs)
    window = engine.rootObjects()[0]
    window.setWidth(width); window.setHeight(height)
    pm.showMindmap()
    window.show()
    QTest.qWait(120)
    overview = find(window, 'reminderOverview')
    pane = find(window, 'mindmapPane')
    assert not overview.property('planningOpen')
    expected = 88 if overview.property('availableContentHeight') < 600 else 104
    assert overview.height() == expected
    assert pane.height() > height * .5
    week = overview.property('weekStart')
    calendar = overview.findChild(QObject, 'reminderCalendar')
    n = calendar.dayNumber(week)
    for i in range(7):
        cell = find(window, 'weekDay_' + calendar.dayKey(n + i))
        p = cell.mapToScene(QPointF())
        assert p.x() >= 0 and p.x() + cell.width() <= width
        assert cell.width() > 30
    for i in range(50):
        tabs.createScheduledGoal('Scheduled activity %s' % i, week, calendar.dayKey(n + 6))
    QTest.qWait(60)
    assert overview.height() == expected
    assert not overview.property('planningOpen')
    assert window.grabWindow().save(str(tmp_path / ('week-%s-%s.png' % (width, height))))
    pane.setProperty('zoom', 0.5)
    before = (pane.x(), pane.y(), pane.width(), pane.height(), pane.property('panX'), pane.property('panY'), pane.property('zoom'))
    overview.openPlanning()
    QTest.qWait(60)
    assert window.grabWindow().save(str(tmp_path / ('month-%s-%s.png' % (width, height))))
    overlay = overview.findChild(QObject, 'planningOverlay')
    assert overlay.property('width') <= width - 32
    assert overlay.property('height') <= height - 32
    overlay.close()
    QTest.qWait(60)
    after = (pane.x(), pane.y(), pane.width(), pane.height(), pane.property('panX'), pane.property('panY'), pane.property('zoom'))
    assert after == before
    assert overview.height() == expected
    window.close()


def test_escape_cancels_drag_before_closing_month(calendar_ui, app):
    from task_model import TabModel
    root, _, overview, calendar, _, click = calendar_ui
    tabs = TabModel()
    tabs.addTab('Main')
    tabs.createScheduledGoal('Move me', '2032-02-02', '2032-02-04')
    overview.setProperty('goalModel', tabs)
    app.processEvents()
    bar = find(root, 'goalBar_' + tabs.scheduledGoals[0]['id'] + '_0')
    p = bar.mapToScene(QPointF(40, 10)).toPoint()
    QTest.mousePress(root, Qt.LeftButton, Qt.NoModifier, p)
    assert value(calendar, 'gesture') is not None
    QTest.keyClick(root, Qt.Key_Escape)
    assert value(calendar, 'gesture') is None
    assert overview.property('planningOpen')
    QTest.mouseRelease(root, Qt.LeftButton, Qt.NoModifier, p)
    QTest.keyClick(root, Qt.Key_Escape)
    QTest.qWait(30)
    assert not overview.property('planningOpen')
    overview.setProperty('goalModel', None)


def test_week_add_activity_does_not_filter_map(project, calendar_ui, app):
    pm, tabs, _, _ = project
    root, _, overview, _, _, click = calendar_ui
    overview.setProperty('goalModel', tabs)
    overview.setProperty('planController', pm.mindmap)
    click('closePlanningMonth')
    overview.selectDate('2032-02-28')
    reset = QSignalSpy(pm.mindmap.resetView)
    click('addWeekActivity_2032-02-29')
    dialog = overview.findChild(QObject, 'goalRangeDialog')
    assert dialog.property('visible')
    assert dialog.property('sourceStart') == '2032-02-29'
    assert dialog.property('sourceEnd') == '2032-02-29'
    assert dialog.property('y') >= 0
    assert dialog.property('y') + dialog.property('height') <= root.height()
    assert overview.property('selectedDate') == '2032-02-28'
    assert pm.mindmap.dateFilter == '2032-02-28'
    assert reset.count() == 0
    dialog.close()
    app.processEvents()
    assert pm.mindmap.dateFilter == '2032-02-28'

    click('filterWeekDay_2032-02-29')
    assert pm.mindmap.dateFilter == '2032-02-29'
    assert not dialog.property('visible')
    day = find(root, 'filterWeekDay_2032-02-29')
    QTest.mouseDClick(root, Qt.LeftButton, Qt.NoModifier,
                     day.mapToScene(day.boundingRect().center()).toPoint())
    QTest.qWait(40)
    assert not dialog.property('visible')
    overview.setProperty('planController', None)
    overview.setProperty('goalModel', None)


def test_calendar_add_preserves_navigation(project, calendar_ui, app):
    pm, tabs, tasks, diagram = project
    root, host, overview, calendar, _, click = calendar_ui
    overview.setProperty('goalModel', tabs)
    overview.setProperty('planController', pm.mindmap)
    overview.setProperty('projectManager', pm)
    click('closePlanningMonth')
    overview.selectDate('2032-02-28')
    before = (tabs.currentTabIndex, overview.property('weekStart'),
              calendar.property('displayedMonth'), calendar.property('displayedYear'),
              list(pm.mindmap.selectedIds))
    reset = QSignalSpy(pm.mindmap.resetView)
    switched = QSignalSpy(tabs.currentTabIndexChanged)
    click('addWeekActivity_2032-02-29')
    dialog = overview.findChild(QObject, 'goalRangeDialog')
    dialog.findChild(QObject, 'goalRangeName').setProperty('text', 'Stay here')
    click('saveGoalRange')
    assert not dialog.property('visible')
    assert tabs.tabCount == 2
    assert (tabs.currentTabIndex, overview.property('weekStart'),
            calendar.property('displayedMonth'), calendar.property('displayedYear'),
            list(pm.mindmap.selectedIds)) == before
    assert overview.property('selectedDate') == '2032-02-28'
    assert pm.mindmap.dateFilter == '2032-02-28'
    assert not overview.property('planningOpen')
    assert reset.count() == switched.count() == 0
    assert find(root, 'weekDay_2032-02-29').property('goalCount') == 1
    assert overview.property('calendarMessage') == 'Added ‘Stay here’'
    overview.setProperty('goalModel', None)
    overview.setProperty('planController', None)
    overview.setProperty('projectManager', None)


@pytest.mark.parametrize('dropdown_date', ['2032-02-28', '2032-02-29'])
def test_dropdown_browses_day_without_refreshing_map(project, calendar_ui, app, dropdown_date):
    pm, tabs, _, _ = project
    root, _, overview, _, refresh, click = calendar_ui
    overview.setProperty('planController', pm.mindmap)
    overview.setProperty('goalModel', tabs)
    goal_id = tabs.createScheduledGoal('Dropdown goal', dropdown_date, dropdown_date)
    refresh([reminder(dropdown_date + 'T18:00:00')])
    click('closePlanningMonth')
    overview.setProperty('weekStart', '2032-02-23')
    overview.selectDate('2032-02-28')
    scene = pm.mindmap.scene
    reset = QSignalSpy(pm.mindmap.resetView)
    changed = QSignalSpy(pm.mindmap.sceneChanged)
    click('weekAgenda_' + dropdown_date)
    assert overview.property('selectedDate') == '2032-02-28'
    assert pm.mindmap.dateFilter == '2032-02-28'
    assert pm.mindmap.scene == scene
    assert reset.count() == 0 and changed.count() == 0
    assert overview.property('agendaDate') == dropdown_date
    assert [g['id'] for g in value(overview, 'filteredGoals')] == [goal_id]
    assert len(value(overview, 'filteredReminders')) == 1
    assert find(root, 'reminderRow_task').isVisible()
    popup = overview.findChild(QObject, 'weekAgendaPopup')
    popup.close()
    app.processEvents()
    assert overview.property('agendaDate') == '2032-02-28'
    assert reset.count() == 0 and changed.count() == 0
    day = find(root, 'weekDay_' + dropdown_date)
    QTest.mouseClick(root, Qt.LeftButton, Qt.NoModifier,
                    day.mapToScene(QPointF(day.width()/2, 10)).toPoint())
    assert pm.mindmap.dateFilter == dropdown_date
    assert reset.count() == 1
    overview.setProperty('planController', None)
    overview.setProperty('goalModel', None)


def test_day_agenda_separates_single_and_multi_day_activities(calendar_ui, app):
    from task_model import TabModel
    root, _, overview, _, refresh, click = calendar_ui
    tabs = TabModel()
    tabs.addTab('Main')
    single = tabs.createScheduledGoal('Day activity', '2032-02-28', '2032-02-28')
    multi = tabs.createScheduledGoal('Long activity', '2032-02-27', '2032-02-29')
    overview.setProperty('goalModel', tabs)
    refresh([reminder('2032-02-28T18:00:00')])
    click('closePlanningMonth')
    click('weekAgenda_2032-02-28')
    assert [g['id'] for g in value(overview, 'singleDayGoals')] == [single]
    assert [g['id'] for g in value(overview, 'multiDayGoals')] == [multi]
    divider = find(root, 'agendaDurationDivider')
    def scene_y(name):
        return find(root, name).mapToScene(QPointF()).y()
    assert divider.isVisible()
    assert scene_y('openGoal_' + single) < scene_y('agendaDurationDivider')
    assert scene_y('reminderRow_task') < scene_y('agendaDurationDivider')
    assert scene_y('agendaDurationDivider') < scene_y('multiDayAgendaHeading') < scene_y('openGoal_' + multi)
    tabs.setGoalRange(multi, '2032-02-28', '2032-02-28')
    app.processEvents()
    assert len(value(overview, 'singleDayGoals')) == 2
    assert not value(overview, 'multiDayGoals')
    assert not divider.isVisible()
    assert not find(root, 'multiDayAgendaHeading').isVisible()
    overview.setProperty('goalModel', None)


def test_week_goal_optional_reminder(project, calendar_ui):
    pm, tabs, _, _ = project
    root, _, overview, _, _, click = calendar_ui
    overview.setProperty('goalModel', tabs)
    overview.setProperty('projectManager', pm)
    click('closePlanningMonth')
    click('addWeekActivity_2032-02-29')
    name = find(root, 'goalRangeName')
    name.setProperty('text', 'Call Alex')
    toggle = find(root, 'goalRangeRemind')
    assert not toggle.property('checked')
    click('goalRangeRemind')
    assert find(root, 'goalReminderDate').property('text') == '2032-02-29'
    time = find(root, 'goalReminderTime')
    assert time.property('text') == '09:00'
    time.setProperty('text', '25:00')
    click('saveGoalRange')
    assert find(root, 'goalRangeError').property('visible')
    assert tabs.tabCount == 1
    time.setProperty('text', '14:35')
    click('addAnotherGoalRange')
    assert tabs.tabCount == 2
    entry, = pm.getActiveReminders()
    assert pm.mindmap.links[entry['nodeId']] == tabs.scheduledGoals[0]['id']
    assert pm.mindmap.reminderData(entry['nodeId'])['reminderAt'] == '2032-02-29 14:35'
    assert not toggle.property('checked')
    name.setProperty('text', 'No alert')
    click('saveGoalRange')
    assert tabs.tabCount == 3
    assert len(pm.getActiveReminders()) == 1
    overview.setProperty('goalModel', None)
    overview.setProperty('projectManager', None)
