"""Project-owned mindmap with stable tab references and a QML-facing editor API."""
from actiondraw.recurrence import load_repeat, repeat_text, next_occurrence
import copy
import json
import uuid
from contextlib import contextmanager
import math
import time
import weakref
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QObject, Property, QUrl, Signal, Slot, QMimeData
from PySide6.QtGui import QFont, QFontMetricsF, QGuiApplication

from . import mindmap_markdown as markdown
from ._vendor.pyplane.model import MindMap, Node
from ._vendor.pyplane.layout import Box, assigned_sides, layout
from ._vendor.pyplane.mm import dumps, loads
from .causal_model import (
    empty_causal_model_state, normalize_causal_model_state, record_causal_imports,
)
from .outline_clipboard import (
    looks_like_opml,
    outline_to_indented_text,
    outline_to_opml,
    parse_opml_text,
    parse_text_hierarchy,
)


class _Occurrence:
    """A display placement; edits go to its canonical content or physical edge.

    The persisted model remains a tree. Reference expansion only happens here,
    so removing a placement never traverses into the referenced tab's content.
    """

    def __init__(self, placement, content, path=(), parent=None, reference=False):
        self.placement = placement
        self.content = content
        self.path = path
        self.id = '/'.join((*path, placement.id)) if path else placement.id
        self.parent = parent
        self.children = []
        self.reference = reference

    @property
    def child_path(self):
        return (*self.path, self.placement.id) if self.reference else self.path

    def __getattr__(self, name):
        return getattr(self.content, name)

    @property
    def text(self):
        return self.content.text

    @text.setter
    def text(self, value):
        self.content.text = value

    @property
    def note(self):
        return self.content.note

    @note.setter
    def note(self, value):
        self.content.note = value

    @property
    def folded(self):
        return self.placement.folded

    @folded.setter
    def folded(self, value):
        self.placement.folded = value

    @property
    def side(self):
        return self.placement.side

    @side.setter
    def side(self, value):
        self.placement.side = value

    def walk(self):
        yield self
        for child in self.children:
            yield from child.walk()

    def ancestors(self):
        parent = self.parent
        while parent is not None:
            yield parent
            parent = parent.parent

    def add_child(self, text='', **kwargs):
        node = self.content.add_child(text, **kwargs)
        child = _Occurrence(node, node, self.child_path, self)
        self.children.append(child)
        return child

    def move_to(self, parent, index=None):
        self.placement.move_to(_content(parent), index)
        self.parent = parent
        self.path = parent.child_path if isinstance(parent, _Occurrence) else ()
        self.id = '/'.join((*self.path, self.placement.id)) if self.path else self.placement.id

    def remove(self):
        self.placement.remove()

    def __copy__(self):
        return Node(text=self.text, id=self.id, folded=self.folded,
                    side=self.side, note=self.note, style=self.style)


def _content(node):
    return node.content if isinstance(node, _Occurrence) else node


def _placement(node):
    return node.placement if isinstance(node, _Occurrence) else node


class MindMapController(QObject):
    changed = Signal()
    sceneChanged = Signal()
    resetView = Signal()
    scopeChanging = Signal(str, str)
    tabActivated = Signal(str)
    parentContextRequested = Signal(str)
    revealNode = Signal(str)
    errorOccurred = Signal(str)
    clipboardChanged = Signal()
    planChanged = Signal()
    loading = Signal()
    historyRestored = Signal()
    editorVisibleChanged = Signal()

    def __init__(self, tab_model=None, parent=None):
        super().__init__(parent)
        self._tabs = tab_model
        self.map = MindMap('Project')
        self.links = {}
        self.references = {}
        self.text_links = {}
        self._clipboard_project = uuid.uuid4().hex
        self._completed = set()
        self._measure_progress = set()
        self.reminders = {}
        self.deadlines = {}
        self._bookmarks = []
        self._kanban = {}
        self.plan_schedules = {}
        self.plan_ranges = {}
        self.causal_diagrams = {}
        self._init_view()
        self._undo = []
        self._redo = []
        self._creating_tab = False
        self._changing_tabs = False
        self.exchange_tabs = None
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.dataChanged.connect(self.clipboardChanged)
        if tab_model is not None:
            tab_model.tabsChanged.connect(self.reconcile)
            tab_model.priorityRanksChanged.connect(self.reconcile)
            tab_model.kanbanChanged.connect(self.planChanged)
            tab_model.scheduledGoalsChanged.connect(self.sceneChanged)
        self.planChanged.connect(self.sceneChanged)
        self.reconcile()

    def _init_view(self):
        self._node_editor = None
        self._projection_key = None
        self._projection_nodes = {}
        self._date_filter = ""
        self._activity_filter = ""
        self._scope_tab = None
        self._view_selections = {}
        self._selected = self.map.root.id
        self._selected_ids = [self._selected]
        self._selection_anchor = self._selected
        self._cut_ids = []
        self._search_query = ''
        self._priority_filter = 1.0
        self._drop_cache = None
        self.sceneChanged.connect(self.clearDropTargets)
        self.changed.connect(self.clearDropTargets)

    @Property(str, notify=sceneChanged)
    def mapTitle(self):
        return self.calendarFilterText if self.calendarFilterActive else self.view_root.text

    @Property(int, notify=sceneChanged)
    def goalIndex(self):
        return self._tab_index(self._scope_tab)

    @Slot(QObject, result=QObject)
    def createFocusView(self, window):
        return _FocusView(self, window)

    def _validate_view_selection(self):
        if not self._is_date_root(self._selected):
            ids = [key for key in self._selected_ids if self._in_scope(self._find(key))]
            if not ids or ids != self._selected_ids or self._selected not in ids:
                self._set_selection(ids or [self.view_root.id])
        self._cut_ids = [key for key in self._cut_ids if self._find(key)]
        self._sync_filter_selection()

    @property
    def exchange_tabs(self):
        return self._tab_history_handler() if self._tab_history_handler else None

    @exchange_tabs.setter
    def exchange_tabs(self, handler):
        # A bound ProjectManager method would otherwise keep both QObjects alive
        # in a Python cycle after their QML engine has been destroyed.
        self._tab_history_handler = weakref.WeakMethod(handler) if handler else None

    @property
    def _canonical_root(self):
        activity = self._activity_node()
        if activity is not None:
            return activity
        if self._scope_tab:
            for node_id, tab_id in self.links.items():
                if tab_id == self._scope_tab:
                    return self.map.find(node_id) or self.map.root
        return self.map.root

    @property
    def view_root(self):
        root = self._canonical_root
        if not self.references:
            self._projection_key = None
            self._projection_nodes = {}
            self._projection_root = None
            return root
        # Include topology in the cache key: callers may also edit the model
        # directly (imports and existing integrations do this).
        key = (id(self.map), root.id, tuple(self.links.items()),
               tuple(self.references.items()),
               tuple((n.id, tuple(c.id for c in n.children)) for n in self.map.walk()))
        if key != self._projection_key:
            targets = {tab: self.map.find(key) for key, tab in self.links.items()}
            nodes = {}

            def expand(node, path=(), parent=None, active=frozenset()):
                if node.id in active:
                    raise ValueError('A tab reference would create a circular mindmap.')
                target = targets.get(self.references.get(node.id), node)
                occurrence = _Occurrence(node, target, path, parent, node.id in self.references)
                nodes[occurrence.id] = occurrence
                active = active | {node.id, target.id}
                occurrence.children = [expand(child, occurrence.child_path, occurrence, active)
                                       for child in target.children]
                return occurrence

            self._projection_root = expand(root)
            self._projection_nodes = nodes
            self._projection_key = key
        return self._projection_root

    def _find(self, node_id):
        if self.references:
            self.view_root
            if node_id in self._projection_nodes:
                return self._projection_nodes[node_id]
        return self.map.find(node_id)

    @property
    def _date_root_id(self):
        return 'calendar-day:' + self._date_filter if self._date_filter else ''

    def _is_date_root(self, node_id):
        return bool(self._date_filter and node_id == self._date_root_id)

    def _display_id(self, node):
        return self._date_root_id if self._date_filter and node is self.view_root else node.id

    def _date_root_data(self):
        # Only the scene and selection expose this identity. _find deliberately
        # resolves stored nodes only, so content mutations reject the day root.
        return {'id': self._date_root_id, 'sourceId': '', 'text': self._date_filter,
                'note': '', 'isVirtualDateRoot': True, 'isViewRoot': True,
                'isTab': False, 'isReference': False, 'folded': False,
                'bold': False, 'completed': False, 'bookmarked': False,
                'hasNote': False, 'hasCausalDiagram': False,
                'measureProgress': False, 'showCompletionCheckbox': False,
                'progressPercent': 0, 'priorityScore': None, 'priorityLevel': 0, 'priorityRank': 0,
                **self._plan_data(self._date_root_id),
                **self._reminder_data(self._date_root_id),
                **self._deadline_data(self._date_root_id)}

    def _create_day_activity(self, title):
        title = title.strip()
        if not self._date_filter or self._tabs is None or not title:
            return False
        goal_id = self._tabs.createScheduledGoal(title, self._date_filter, self._date_filter)
        if not goal_id:
            return False
        node_id = next(key for key, tab in self.links.items() if tab == goal_id)
        self.select(node_id)
        self.revealNode.emit(node_id)
        return True

    @Slot(str, result=str)
    def sourceNodeId(self, node_id):
        node = self._find(node_id)
        return _content(node).id if node is not None else node_id

    def _tab_id(self, node):
        return self.links.get(_content(node).id) if node is not None else None

    def _record_node_visit(self, node):
        """Keep the nearest owning tab handy when navigating its nodes."""
        if self._tabs is None:
            return
        while node is not None:
            tab_id = self._tab_id(node)
            if tab_id is not None:
                self._tabs._recordRecentTab(self._tabs.goalIndex(tab_id))
                return
            node = node.parent

    @Slot(str, result=str)
    def calendarActivityId(self, node_id):
        """Resolve placements to the existing goal or canonical node activity."""
        node = self._find(node_id)
        if node is None:
            return ''
        tab_id = self._tab_id(node)
        if tab_id is not None:
            return tab_id if self._tabs is not None and self._tabs.goalIndex(tab_id) >= 0 else ''
        return 'plan:' + _content(node).id

    @Slot(str, result='QVariantMap')
    def goalData(self, node_id):
        """Return the existing goal for a node or one of its references."""
        tab_id = self._tab_id(self._find(node_id))
        if self._tabs is None or tab_id is None:
            return {}
        return self._tabs.getTabSummary(self._tabs.goalIndex(tab_id))

    @staticmethod
    def _validate_references(mindmap, links, references):
        if not isinstance(references, dict):
            raise ValueError('Malformed mindmap tab references')
        nodes = {n.id: n for n in mindmap.walk()}
        targets = {tab: key for key, tab in links.items()}
        for key, tab in references.items():
            if (not isinstance(key, str) or not isinstance(tab, str)
                    or key not in nodes or tab not in targets or key in links
                    or key == mindmap.root.id or nodes[key].children):
                raise ValueError('Malformed mindmap tab reference')
        # Iterative three-colour DFS includes physical children and reference
        # edges. A finished node may be visited from any number of placements.
        finished, active = set(), set()
        stack = [(mindmap.root.id, False)]
        while stack:
            key, leaving = stack.pop()
            if leaving:
                active.remove(key)
                finished.add(key)
                continue
            if key in active:
                raise ValueError('A tab reference would create a circular mindmap.')
            if key in finished:
                continue
            active.add(key)
            stack.append((key, True))
            children = [n.id for n in nodes[key].children]
            if key in references:
                children.append(targets[references[key]])
            stack.extend((child, False) for child in reversed(children))

    def _prune_references(self):
        targets = set(self.links.values())
        for key, tab in list(self.references.items()):
            node = self.map.find(key)
            if node is None or tab not in targets:
                if node is not None:
                    node.remove()
                del self.references[key]
            elif node is not None:
                target_id = next(k for k, v in self.links.items() if v == tab)
                node.text = self.map.find(target_id).text

    @Property(str, notify=changed)
    def openedNodeId(self):
        node = self._activity_node() or self.view_root
        return _placement(node).id

    @Property(bool, notify=changed)
    def canNavigateToParent(self):
        return bool(self.parentContext(self.openedNodeId))

    @Slot(str, result='QVariantMap')
    def parentContext(self, node_id):
        node = self._find(node_id)
        if node is None:
            return {}
        node = _placement(node)
        return {'nodeId': node.id, 'parentId': node.parent.id} if node.parent else {}

    @Slot(str)
    def navigateToParent(self, node_id):
        if self.parentContext(node_id):
            self.parentContextRequested.emit(node_id)

    @Slot(str, result=bool)
    def canAssignParent(self, node_id):
        node = self._find(node_id)
        return node is not None and _placement(node) is not self.map.root

    def _parent_destination(self, node):
        if node is None:
            return None
        node = _content(node)
        tab = self.references.get(node.id)
        if tab:
            return self.map.find(next((key for key, value in self.links.items() if value == tab), ''))
        return node

    def _parent_forbidden(self, node):
        # Follow reference edges as well as structural children to reject DAG cycles.
        targets = {tab: key for key, tab in self.links.items()}
        nodes = {item.id: item for item in self.map.walk()}
        pending, forbidden = [node.id], set()
        while pending:
            key = pending.pop()
            if key in forbidden:
                continue
            forbidden.add(key)
            pending.extend(child.id for child in nodes[key].children)
            if key in self.references:
                target = targets.get(self.references[key])
                if target:
                    pending.append(target)
        return forbidden

    @Slot(str, str, result='QVariantList')
    def parentOptions(self, node_id, query):
        if not self.canAssignParent(node_id):
            return []
        node = _placement(self._find(node_id))
        forbidden = self._parent_forbidden(node)
        query = query.strip().casefold()
        result = []
        for candidate in self.map.walk():
            target = self._parent_destination(candidate)
            if target is None or target.id in forbidden or target is node.parent:
                continue
            path = ' / '.join(n.text for n in [*reversed(list(candidate.ancestors())), candidate])
            if not query or query in path.casefold():
                result.append({'nodeId': candidate.id, 'name': target.text, 'path': path})
        return sorted(result, key=lambda item: (item['path'].casefold(), item['nodeId']))

    @Slot(str, str, result=bool)
    def assignParent(self, node_id, parent_id):
        if not self.canAssignParent(node_id):
            self.errorOccurred.emit('This node can no longer be moved.')
            return False
        node = _placement(self._find(node_id))
        target = self._parent_destination(self._find(parent_id))
        if target is None or target is node.parent or target.id in self._parent_forbidden(node):
            self.errorOccurred.emit('Choose a different parent outside this branch; circular references are not allowed.')
            return False
        def mutate():
            node.move_to(target)
            target.folded = False
        if not self._commit(mutate):
            return False
        self.parentContextRequested.emit(node.id)
        return True

    @Slot(str, result='QVariantList')
    def tabReferenceOptions(self, query):
        query = query.strip().casefold()
        result = []
        for key, tab in self.links.items():
            node = self.map.find(key)
            path = ' / '.join(n.text for n in [*reversed(list(node.ancestors())), node])
            if not query or query in node.text.casefold() or query in path.casefold():
                result.append({'tabId': tab, 'name': node.text, 'path': path})
        return result

    @Slot(str, str, result=bool)
    def addTabReference(self, parent_id, tab_id):
        parent = self._find(parent_id)
        if not self._in_scope(parent) or tab_id not in self.links.values():
            self.errorOccurred.emit('The destination or goal no longer exists.')
            return False
        created = []

        def mutate():
            target_id = next(key for key, tab in self.links.items() if tab == tab_id)
            node = parent.add_child(self.map.find(target_id).text)
            self.references[_placement(node).id] = tab_id
            parent.folded = False
            created.append(node.id)
            # Do not expand the new edge until graph validation succeeds.

        if not self._commit(mutate):
            return False
        self._set_selection(created)
        self.clearSearch()
        self.changed.emit()
        self.revealNode.emit(created[0])
        return True

    @Property(bool, notify=changed)
    def tabScoped(self):
        return self._scope_tab is not None

    def set_scope(self, tab_id=None):
        self.clearCalendarFilter()
        if self._scope_tab == tab_id:
            return
        self.clearSearch()
        self._priority_filter = 1.0
        self.scopeChanging.emit(self._scope_tab or '', tab_id or '')
        self._view_selections[self._scope_tab] = self._selection_state()
        self._scope_tab = tab_id
        self._set_selection([self.view_root.id])
        if tab_id in self._view_selections:
            self._restore_selection(self._view_selections[tab_id])
            ids = [key for key in self._selected_ids if self._in_scope(self._find(key))]
            self._set_selection(ids or [self.view_root.id])
        self._cut_ids = []
        self.sceneChanged.emit()
        self.changed.emit()

    def _in_scope(self, node):
        return node is not None and (node is self.view_root or self.view_root in node.ancestors())

    @staticmethod
    def _normalize_kanban_placement(status, slot_hour=-1):
        normalized_status = str(status or '').strip().lower()
        if normalized_status not in {'todo', 'ready', 'in_progress', 'done'}:
            return None
        if normalized_status != 'in_progress':
            return {'status': normalized_status, 'slot_hour': -1}
        try:
            hour = int(slot_hour)
        except (TypeError, ValueError):
            return None
        if not 8 <= hour <= 17:
            return None
        return {'status': normalized_status, 'slot_hour': hour}

    def _tab_index(self, tab_id):
        if self._tabs is None or tab_id is None:
            return -1
        return next((index for index, tab in enumerate(self._tabs.getAllTabs())
                     if tab.id == tab_id), -1)

    def _notify_plan(self):
        self.planChanged.emit()

    @Property(str, notify=planChanged)
    def planReadyLabel(self):
        count = 0
        if self._tabs is not None:
            count += sum(tab.kanban_status == 'ready' for tab in self._tabs.getAllTabs())
        count += sum(placement['status'] == 'ready' for placement in self._kanban.values())
        noun = 'task' if count == 1 else 'tasks'
        return f"Ready ({count} {noun})"

    @Property('QVariantList', notify=planChanged)
    def planHourOptions(self):
        counts = {hour: 0 for hour in range(8, 18)}
        if self._tabs is not None:
            for tab in self._tabs.getAllTabs():
                if tab.kanban_status == 'in_progress' and tab.kanban_slot_hour in counts:
                    for hour in range(tab.kanban_slot_hour, min(18, tab.kanban_slot_hour + tab.kanban_duration_hours)):
                        counts[hour] += 1
        for placement in self._kanban.values():
            if placement['status'] == 'in_progress' and placement['slot_hour'] in counts:
                for hour in range(placement['slot_hour'], min(18, placement['slot_hour'] + placement.get('duration_hours', 1))):
                    counts[hour] += 1
        return [{'hour': hour, 'count': counts[hour],
                 'label': f"{hour:02d}:00 ({counts[hour]} "
                          f"{'task' if counts[hour] == 1 else 'tasks'})"}
                for hour in range(8, 18)]

    def _add_selected_to_placement(self, status, slot_hour=-1):
        return self._add_nodes_to_placement(self._selected_ids, status, slot_hour)

    def _add_nodes_to_placement(self, node_ids, status, slot_hour=-1):
        placement = self._normalize_kanban_placement(status, slot_hour)
        if placement is None:
            return False
        changed = False
        for node_id in dict.fromkeys(self.sourceNodeId(key) for key in node_ids):
            before = self._plan_placement(node_id)
            previous_range = self.plan_ranges.get(node_id)
            if self._place_plan_node(node_id, status, slot_hour):
                day = datetime.fromtimestamp(time.time()).date().isoformat()
                self.setGoalRange("plan:" + node_id, day, day)
                changed = (changed or before != self._plan_placement(node_id)
                           or previous_range != self.plan_ranges.get(node_id))
        return changed

    def _goal_plan_nodes(self, goal_id):
        return [node_id for node_id, tab_id in self.links.items()
                if tab_id == goal_id and self.map.find(node_id) is not None]

    @Slot(str, result=bool)
    def addGoalToReady(self, goal_id):
        return self._add_nodes_to_placement(self._goal_plan_nodes(goal_id), 'ready')

    @Slot(str, int, result=bool)
    def addGoalToPlan(self, goal_id, hour):
        return self._add_nodes_to_placement(self._goal_plan_nodes(goal_id), 'in_progress', hour)

    @Slot(str, int, result=bool)
    def scheduleGoalToWeekday(self, goal_id, weekday):
        return self._schedule_nodes(self._goal_plan_nodes(goal_id), weekday)

    def _place_plan_node(self, node_id, status, slot_hour=-1):
        tab_id = self.links.get(node_id)
        if tab_id is not None:
            index = self._tab_index(tab_id)
            return index >= 0 and self._tabs.setKanbanPlacement(index, status, slot_hour)
        return self.setNodeKanbanPlacement(node_id, status, slot_hour)

    @staticmethod
    def _weekday_at(weekday, now=None):
        now = datetime.fromtimestamp(time.time()) if now is None else now
        day = now.date() + timedelta(days=(weekday - now.weekday()) % 7)
        return datetime.combine(day, datetime.min.time()).replace(hour=8).timestamp()

    @Property('QVariantList', notify=planChanged)
    def planWeekdayOptions(self):
        now = datetime.fromtimestamp(time.time())
        options = []
        for weekday in range(7):
            at = self._weekday_at(weekday, now)
            date = datetime.fromtimestamp(at)
            count = sum(datetime.fromtimestamp(value['at']).date() == date.date()
                        for value in self.plan_schedules.values())
            options.append({'weekday': weekday, 'at': at, 'count': count,
                            'label': f"{date:%A} {date.day} {date:%b} ({count} "
                                     f"{'task' if count == 1 else 'tasks'})"})
        return options

    @Slot(int, result=bool)
    def scheduleSelectedToWeekday(self, weekday):
        return self._schedule_nodes(self._selected_ids, weekday)

    @Slot(str, int, result=bool)
    def scheduleNodeToWeekday(self, node_id, weekday):
        return self._schedule_nodes([node_id], weekday)

    def _schedule_nodes(self, node_ids, weekday):
        if type(weekday) is not int or not 0 <= weekday <= 6:
            return False
        ids = {self.sourceNodeId(key) for key in node_ids}
        ids = {key for key in ids if self.map.find(key) is not None}
        if not ids:
            return False
        at = self._weekday_at(weekday)
        day = datetime.fromtimestamp(at).date().isoformat()
        def mutate():
            self.plan_schedules.update({key: {'at': at} for key in ids})
            self.plan_ranges.update({key: {'startDate': day, 'endDate': day} for key in ids})
        return self._commit(mutate)

    @Slot(str)
    def cancelPlanSchedule(self, node_id):
        node_id = self.sourceNodeId(node_id)
        if node_id in self.plan_schedules:
            self._commit(lambda: self.plan_schedules.pop(node_id, None))

    def consume_plan_schedule(self, node_id):
        # Delivery is external to editing history and must never be replayed by undo.
        schedule = self.plan_schedules.pop(node_id, None)
        if schedule is not None and self.map.find(node_id) is not None:
            day = datetime.fromtimestamp(schedule['at']).date().isoformat()
            self.plan_ranges[node_id] = {'startDate': day, 'endDate': day}
        for payload, _, _ in self._undo + self._redo:
            payload.get('plan_schedules', {}).pop(node_id, None)
            if node_id in self.plan_ranges and node_id in payload.get('plan_ranges', {}):
                payload['plan_ranges'][node_id] = copy.deepcopy(self.plan_ranges[node_id])
        self.changed.emit()
        self._notify_plan()

    def _plan_placement(self, node_id):
        tab_index = self._tab_index(self.links.get(node_id))
        if tab_index >= 0:
            tab = self._tabs.getAllTabs()[tab_index]
            return {'status': tab.kanban_status, 'slot_hour': tab.kanban_slot_hour,
                    'added_at': tab.kanban_added_at, 'duration_hours': tab.kanban_duration_hours}
        return self._kanban.get(node_id, {})

    @Slot(str, result='QVariantMap')
    def planData(self, node_id):
        return self._plan_data(self.sourceNodeId(node_id))

    def _plan_data(self, node_id):
        placement = self._plan_placement(node_id)
        status = placement.get('status', 'unscheduled')
        on_board = status != 'unscheduled'
        schedule = self.plan_schedules.get(node_id)
        lines = []
        if on_board:
            location = {'todo': 'To Do', 'ready': 'Ready', 'done': 'Done',
                        'in_progress': 'In Progress'}.get(status, status)
            hour = placement.get('slot_hour', -1)
            if status == 'in_progress' and hour >= 0:
                location += f' · {hour:02d}:00'
            lines.append('Kanban → ' + location)
            if placement.get('added_at') is not None:
                lines.append('Added ' + datetime.fromtimestamp(placement['added_at']).strftime('%Y-%m-%d %H:%M'))
        if schedule:
            lines.append('Scheduled → Ready · ' + datetime.fromtimestamp(schedule['at']).strftime('%A %Y-%m-%d %H:%M'))
        return {'planVisible': on_board or schedule is not None,
                'planState': 'combined' if on_board and schedule else 'board' if on_board else 'pending',
                'planTooltip': '\n'.join(lines)}

    @Slot(int, result=bool)
    def addSelectedToPlan(self, hour):
        return self._add_selected_to_placement('in_progress', hour)

    @Slot(result=bool)
    def addSelectedToReady(self):
        return self._add_selected_to_placement('ready', -1)

    @Slot(str, str, int, result=bool)
    def setNodeKanbanPlacement(self, node_id, status, slot_hour=-1):
        node_id = self.sourceNodeId(node_id)
        node = self._find(node_id)
        placement = self._normalize_kanban_placement(status, slot_hour)
        if node is None or node_id in self.links or placement is None:
            return False
        previous = self._kanban.get(node_id)
        placement['duration_hours'] = (previous or {}).get('duration_hours', 1)
        if placement['status'] == 'in_progress' and placement['slot_hour'] + placement['duration_hours'] > 18:
            return False
        if previous is None:
            placement['added_at'] = time.time()
        elif 'added_at' in previous:
            placement['added_at'] = previous['added_at']
        if previous == placement:
            return True
        self._kanban[node_id] = placement
        self.changed.emit()
        self._notify_plan()
        return True

    @Slot(str, int, result=bool)
    def setNodeKanbanDuration(self, node_id, duration):
        node_id = self.sourceNodeId(node_id)
        placement = self._kanban.get(node_id)
        if placement is None or type(duration) is not int or not 1 <= duration <= 10:
            return False
        if placement['status'] == 'in_progress' and placement['slot_hour'] + duration > 18:
            return False
        if placement.get('duration_hours', 1) == duration:
            return True
        return self._commit(lambda: placement.update(duration_hours=duration))

    @Slot(str, result=bool)
    def removeNodeFromPlan(self, node_id):
        node_id = self.sourceNodeId(node_id)
        if node_id not in self._kanban:
            return False
        del self._kanban[node_id]
        self.changed.emit()
        self._notify_plan()
        return True

    @Slot(result='QVariantList')
    def plannedNodeItems(self):
        items = []
        for node_id, placement in self._kanban.items():
            node = self.map.find(node_id)
            if node is None or node_id in self.links:
                continue
            parents = []
            parent = node.parent
            while parent is not None:
                parents.append(parent.text)
                parent = parent.parent
            path = ' › '.join(reversed(parents))
            items.append({'itemId': 'node:' + node_id, 'sourceType': 'node',
                          'sourceId': node_id, 'tabIndex': -1, 'name': node.text,
                          'sourceLabel': 'Mindmap' + (': ' + path if path else ''),
                          'icon': '◇', 'color': '#7f8fd6',
                          'completionPercent': 100 if node_id in self._completed else 0,
                          'activeTaskTitle': '', 'kanbanStatus': placement['status'],
                          'kanbanSlotHour': placement['slot_hour'],
                          'kanbanDurationHours': placement.get('duration_hours', 1)})
        return items

    @Slot()
    def toggleCompleted(self):
        ids = {self.sourceNodeId(key) for key in self._selected_ids}
        if not ids:
            return
        def mutate():
            if ids <= self._completed:
                self._completed.difference_update(ids)
            else:
                self._completed.update(ids)
                for node_id in ids:
                    self.reminders.pop(node_id, None)
        self._commit(mutate)

    @Slot()
    def reconcile(self, *args):
        if self._creating_tab or self._changing_tabs:
            return
        tabs = self._tabs.getAllTabs() if self._tabs is not None else []
        live = {tab.id: tab for tab in tabs}
        nodes = {node.id: node for node in self.map.walk()}
        seen = set()
        for node_id, tab_id in list(self.links.items()):
            if node_id not in nodes or tab_id not in live or tab_id in seen:
                self.plan_schedules.pop(node_id, None)
                del self.links[node_id]
            else:
                nodes[node_id].text = live[tab_id].name
                seen.add(tab_id)
        for tab in tabs:
            if tab.id not in seen:
                self.links[self.map.root.add_child(tab.name).id] = tab.id
        self._prune_references()
        nodes = {node.id: node for node in self.map.walk()}
        self.text_links = {key: value for key, value in self.text_links.items() if key in nodes}
        self._completed.intersection_update(nodes)
        self._measure_progress.intersection_update(nodes)
        self._bookmarks = [key for key in self._bookmarks if key in nodes]
        self.reminders = {key: value for key, value in self.reminders.items() if key in nodes}
        self.deadlines = {key: value for key, value in self.deadlines.items() if key in nodes}
        self.plan_schedules = {key: value for key, value in self.plan_schedules.items() if key in nodes}
        self.plan_ranges = {key: value for key, value in self.plan_ranges.items() if key in nodes}
        self.causal_diagrams = {key: value for key, value in self.causal_diagrams.items() if key in nodes}
        self._kanban = {key: value for key, value in self._kanban.items()
                        if key in nodes and key not in self.links}
        self._validate_view_selection()
        self.sceneChanged.emit()
        self.changed.emit()
        self._notify_plan()

    def to_dict(self):
        return {'version': 1, 'xml': dumps(self.map).decode('utf-8'),
                'text_links': copy.deepcopy(self.text_links),
                'tab_links': dict(self.links), 'tab_references': dict(self.references), 'completed': sorted(self._completed),
                'reminders': copy.deepcopy(self.reminders), 'bookmarks': list(self._bookmarks),
                'measure_progress': sorted(self._measure_progress),
                'deadlines': copy.deepcopy(self.deadlines),
                'kanban': copy.deepcopy(self._kanban),
                'plan_schedules': copy.deepcopy(self.plan_schedules),
                'plan_ranges': copy.deepcopy(self.plan_ranges),
                'causal_diagrams': copy.deepcopy(self.causal_diagrams)}

    @staticmethod
    def decode(payload):
        if not isinstance(payload, dict) or payload.get('version') != 1:
            raise ValueError('Unsupported or malformed mindmap payload')
        if not isinstance(payload.get('xml'), str) or not isinstance(payload.get('tab_links'), dict):
            raise ValueError('Malformed mindmap data')
        mindmap = loads(payload['xml'].encode('utf-8'))
        # PyPlane flattens rich notes when reading Freeplane documents. Our editor
        # writes plain text in a single paragraph; retain its exact whitespace.
        for node in mindmap.walk():
            paragraph = node._xml.find("richcontent[@TYPE='NOTE']/html/body/p")
            if paragraph is not None and not len(paragraph):
                node.note = paragraph.text or ''
                node._original_note = node.note
        diagrams = payload.get('causal_diagrams', {})
        if (not isinstance(diagrams, dict)
                or any(not isinstance(key, str) or mindmap.find(key) is None
                       or not isinstance(value, dict) for key, value in diagrams.items())):
            raise ValueError('Malformed mindmap causal diagrams')
        markdown.validate_bindings(payload.get('text_links', {}), mindmap)
        links = payload['tab_links']
        if any(not isinstance(k, str) or not isinstance(v, str) or mindmap.find(k) is None
               for k, v in links.items()):
            raise ValueError('Malformed mindmap tab links')
        if mindmap.root.id in links or len(set(links.values())) != len(links):
            raise ValueError('Duplicate tab links or linked mindmap root')
        MindMapController._validate_references(mindmap, links, payload.get('tab_references', {}))
        completed = payload.get('completed', [])
        if (not isinstance(completed, list)
                or any(not isinstance(key, str) or mindmap.find(key) is None for key in completed)
                or len(set(completed)) != len(completed)):
            raise ValueError('Malformed mindmap completion data')
        measure_progress = payload.get('measure_progress', [])
        if (not isinstance(measure_progress, list)
                or any(not isinstance(key, str) or mindmap.find(key) is None
                       for key in measure_progress)
                or len(set(measure_progress)) != len(measure_progress)):
            raise ValueError('Malformed mindmap progress settings')
        bookmarks = payload.get('bookmarks', [])
        if (not isinstance(bookmarks, list)
                or any(not isinstance(key, str) or mindmap.find(key) is None for key in bookmarks)
                or len(set(bookmarks)) != len(bookmarks)):
            raise ValueError('Malformed mindmap bookmarks')
        reminders = payload.get('reminders', {})
        if not isinstance(reminders, dict):
            raise ValueError('Malformed mindmap reminders')
        for node_id, reminder in reminders.items():
            if (not isinstance(node_id, str) or mindmap.find(node_id) is None
                    or not isinstance(reminder, dict)
                    or type(reminder.get('at')) not in (int, float)
                    or type(reminder.get('send_notification')) is not bool):
                raise ValueError('Malformed mindmap reminder')
            try:
                if not math.isfinite(reminder['at']):
                    raise ValueError('Non-finite reminder date')
                datetime.fromtimestamp(reminder['at'])
            except (ValueError, OverflowError, OSError) as exc:
                raise ValueError('Malformed mindmap reminder date') from exc
            if reminder.get('repeat') is not None:
                reminder['repeat'] = load_repeat(reminder['repeat'], reminder['at'])
        deadlines = payload.get('deadlines', {})
        if not isinstance(deadlines, dict):
            raise ValueError('Malformed mindmap deadlines')
        for node_id, deadline in deadlines.items():
            if (not isinstance(node_id, str) or mindmap.find(node_id) is None
                    or not isinstance(deadline, dict)
                    or any(type(deadline.get(key)) not in (int, float)
                           for key in ('start', 'duration'))):
                raise ValueError('Malformed mindmap deadline')
            try:
                valid = (math.isfinite(deadline['start'])
                         and math.isfinite(deadline['duration'])
                         and deadline['duration'] > 0
                         and math.isfinite(deadline['start'] + deadline['duration']))
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError('Malformed mindmap deadline')
        kanban = payload.get('kanban', {})
        if not isinstance(kanban, dict):
            raise ValueError('Malformed mindmap kanban data')
        for node_id, placement in kanban.items():
            if (not isinstance(node_id, str) or mindmap.find(node_id) is None
                    or node_id in links or not isinstance(placement, dict)):
                raise ValueError('Malformed mindmap kanban item')
            status = placement.get('status')
            slot_hour = placement.get('slot_hour', -1)
            if status not in {'todo', 'ready', 'in_progress', 'done'}:
                raise ValueError('Malformed mindmap kanban status')
            if (type(slot_hour) is not int
                    or (status == 'in_progress' and not 8 <= slot_hour <= 17)
                    or (status != 'in_progress' and slot_hour != -1)):
                raise ValueError('Malformed mindmap kanban slot')
            duration = placement.get('duration_hours', 1)
            if (type(duration) is not int or not 1 <= duration <= 10
                    or (status == 'in_progress' and slot_hour + duration > 18)):
                raise ValueError('Malformed mindmap kanban duration')
        ranges = payload.get('plan_ranges', {})
        if not isinstance(ranges, dict):
            raise ValueError('Malformed plan ranges')
        for node_id, value in ranges.items():
            if (mindmap.find(node_id) is None or node_id in payload.get('tab_references', {})
                    or not isinstance(value, dict)
                    or not MindMapController._valid_plan_range(value.get('startDate'), value.get('endDate'))):
                raise ValueError('Malformed plan range')
        schedules = payload.get('plan_schedules', {})
        if not isinstance(schedules, dict):
            raise ValueError('Malformed plan schedules')
        for node_id, schedule in schedules.items():
            if (not isinstance(node_id, str) or mindmap.find(node_id) is None
                    or node_id in payload.get('tab_references', {})
                    or not isinstance(schedule, dict)):
                raise ValueError('Malformed plan schedule')
            MindMapController._validate_plan_timestamp(schedule.get('at'))
        for placement in kanban.values():
            if 'added_at' in placement:
                MindMapController._validate_plan_timestamp(placement['added_at'])
        return mindmap, dict(links)

    @staticmethod
    def _validate_plan_timestamp(value):
        try:
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError('Invalid plan timestamp')
            datetime.fromtimestamp(value)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError('Invalid plan timestamp') from exc

    def load(self, payload=None):
        self.loading.emit()
        self._clipboard_project = uuid.uuid4().hex
        self.map, self.links = self.decode(payload) if payload is not None else (MindMap('Project'), {})
        self.references = dict((payload or {}).get('tab_references', {}))
        self.text_links = markdown.note_bindings((payload or {}).get('text_links', {}))
        self._search_query = ''
        self._date_filter = ''
        self._activity_filter = ''
        self._priority_filter = 1.0
        self._completed = set((payload or {}).get('completed', []))
        self._measure_progress = set((payload or {}).get('measure_progress', []))
        self.reminders = copy.deepcopy((payload or {}).get('reminders', {}))
        self.deadlines = copy.deepcopy((payload or {}).get('deadlines', {}))
        self._bookmarks = list((payload or {}).get('bookmarks', []))
        self._kanban = copy.deepcopy((payload or {}).get('kanban', {}))
        self.plan_schedules = copy.deepcopy((payload or {}).get('plan_schedules', {}))
        self.plan_ranges = copy.deepcopy((payload or {}).get('plan_ranges', {}))
        self.causal_diagrams = {key: normalize_causal_model_state(value)
                               for key, value in (payload or {}).get('causal_diagrams', {}).items()}
        self._scope_tab = None
        self._view_selections.clear()
        self._undo.clear()
        self._redo.clear()
        self._set_selection([self.map.root.id])
        self._cut_ids = []
        self.reconcile()
        self.resetView.emit()
        self._notify_plan()

    def migrate_causal_diagrams(self):
        """Consume legacy tab graphs only after canonical tab roots exist."""
        for tab in self._tabs.getAllTabs() if self._tabs is not None else []:
            key = next((key for key, tab_id in self.links.items() if tab_id == tab.id), None)
            state = normalize_causal_model_state(getattr(tab, 'causal_model', None))
            if key is not None and key not in self.causal_diagrams and state != empty_causal_model_state():
                self.causal_diagrams[key] = state
            tab.causal_model = empty_causal_model_state()
        self.sceneChanged.emit()
        self.changed.emit()

    @Slot(str, result=bool)
    def hasCausalDiagram(self, node_id):
        return self._has_causal_diagram(self.sourceNodeId(node_id))

    def _has_causal_diagram(self, key):
        state = self.causal_diagrams.get(key, {})
        return bool(state.get('nodes') or state.get('description', '').strip())

    @Slot(str, result='QVariantMap')
    def causalDiagram(self, node_id):
        return copy.deepcopy(self.causal_diagrams.get(self.sourceNodeId(node_id), empty_causal_model_state()))

    @Slot(str, 'QVariantMap', result=bool)
    def setCausalDiagram(self, node_id, value):
        key = self.sourceNodeId(node_id)
        if self.map.find(key) is None:
            return False
        state = normalize_causal_model_state(value)
        if self.causal_diagrams.get(key) == state:
            return True
        # Retain import history even if the last graph node has been removed.
        return self._commit_causal(key, state)

    @Slot(str, result=bool)
    def removeCausalDiagram(self, node_id):
        key = self.sourceNodeId(node_id)
        if key not in self.causal_diagrams:
            return False
        return self._commit_causal(key, None)

    def _commit_causal(self, key, state):
        """Record an attachment edit without rebuilding unchanged map topology."""
        before = {'causal_owner': key,
                  'causal_state': copy.deepcopy(self.causal_diagrams.get(key))}
        badge = self._has_causal_diagram(key)
        self._last_commit_error = ""
        if state is None:
            self.causal_diagrams.pop(key)
        else:
            self.causal_diagrams[key] = state
        self._undo.append((before, self._selection_state(), None))
        del self._undo[:-100]
        self._redo.clear()
        if badge != self._has_causal_diagram(key):
            self.sceneChanged.emit()
        self.changed.emit()
        return True

    def import_causal_actions(self, node_id, action_ids=None):
        key = self.sourceNodeId(node_id)
        parent = self.map.find(key)
        if parent is None:
            return []
        state = self.causalDiagram(key)
        pending = set(state['action_order']) - set(state['imported_action_ids']['mindmap'])
        keys = list(dict.fromkeys(k for k in (state['action_order'] if action_ids is None else action_ids)
                                 if k in pending))
        labels = {node['id']: node['label'] for node in state['nodes']}
        if not keys:
            return []
        created = []

        def mutate():
            parent.folded = False
            for action_id in keys:
                created.append(parent.add_child(labels[action_id], side='right').id)
            record_causal_imports(state, 'mindmap', keys)
            self.causal_diagrams[key] = state

        return created if self._commit(mutate) else []

    @Property(str, notify=changed)
    def selectedId(self):
        return self._selected

    @Property(str, notify=changed)
    def searchQuery(self):
        return self._search_query

    def _search_matches(self):
        query = self._search_query.casefold()
        if not query:
            return []
        retained = self._priority_nodes()
        return [node for node in self.view_root.walk()
                if node in retained and query in node.text.casefold()]

    @Property(int, notify=changed)
    def searchMatchCount(self):
        return len(self._search_matches())

    @Property(int, notify=changed)
    def searchMatchPosition(self):
        ids = [node.id for node in self._search_matches()]
        return ids.index(self._selected) + 1 if self._selected in ids else 0

    @Slot()
    def clearSearch(self):
        if self._search_query:
            self._search_query = ''
            self.changed.emit()

    @Slot(str)
    def searchText(self, query):
        self._leave_calendar_for(self._selected)
        self._search_query = query
        self.navigateSearch(0)

    @Slot(int)
    def navigateSearch(self, direction):
        matches = self._search_matches()
        if not matches:
            self.changed.emit()
            return
        ids = [node.id for node in matches]
        index = ((ids.index(self._selected) + direction) % len(ids)
                 if self._selected in ids else (-1 if direction < 0 else 0))
        node = matches[index]
        unfolded = False
        root = self.view_root
        for ancestor in (() if node is root else node.ancestors()):
            unfolded = unfolded or ancestor.folded
            ancestor.folded = False
            if ancestor is root:
                break
        self.select(node.id)
        if unfolded:
            self.sceneChanged.emit()
        self.revealNode.emit(node.id)

    @Property('QVariantMap', notify=changed)
    def selectedNode(self):
        if self._is_date_root(self._selected):
            return self._date_root_data()
        node = self._find(self._selected)
        if node is None:
            return {}
        return {'id': node.id, 'sourceId': _content(node).id, 'isVirtualDateRoot': False,
                'isReference': _placement(node).id in self.references, 'text': node.text, 'note': node.note or '',
                'isTab': self._tab_id(node) is not None, 'folded': node.folded,
                'isViewRoot': node is self.view_root, 'completed': _content(node).id in self._completed,
                'hasCausalDiagram': self._has_causal_diagram(_content(node).id),
                'bookmarked': _content(node).id in self._bookmarks,
                'measureProgress': _content(node).id in self._measure_progress,
                **self.reminderData(node.id)}

    @Property('QVariantList', notify=changed)
    def bookmarks(self):
        result = []
        for node_id in self._bookmarks:
            node = self.map.find(node_id)
            if node is not None:
                path = list(reversed(list(node.ancestors()))) + [node]
                result.append({'id': node.id, 'text': node.text,
                               'path': ' / '.join(n.text for n in path)})
        return result

    @Slot(str)
    def toggleBookmark(self, node_id):
        node_id = self.sourceNodeId(node_id)
        if self._find(node_id) is None:
            return
        def mutate():
            if node_id in self._bookmarks:
                self._bookmarks.remove(node_id)
            else:
                self._bookmarks.append(node_id)
        self._commit(mutate)

    @Slot(str)
    def toggleMeasureProgress(self, node_id):
        node_id = self.sourceNodeId(node_id)
        if self._find(node_id) is None:
            return
        def mutate():
            if node_id in self._measure_progress:
                self._measure_progress.remove(node_id)
            else:
                self._measure_progress.add(node_id)
        self._commit(mutate)

    @Slot(str, result=bool)
    def measuresProgress(self, node_id):
        node_id = self.sourceNodeId(node_id)
        return node_id in self._measure_progress

    @Slot(str)
    def jumpToBookmark(self, node_id):
        if node_id in self._bookmarks:
            self.reveal_reminder(node_id)

    @Slot(str, result='QVariantMap')
    def reminderData(self, node_id):
        return self._reminder_data(self.sourceNodeId(node_id))

    def _reminder_data(self, node_id):
        reminder = self.reminders.get(node_id)
        return {'repeat': reminder.get('repeat') or {} if reminder else {},
                'repeatText': repeat_text(reminder.get('repeat')) if reminder else '',
                'reminderActive': reminder is not None,
                'reminderAt': datetime.fromtimestamp(reminder['at']).strftime('%Y-%m-%d %H:%M') if reminder else '',
                'reminderSendNotification': reminder['send_notification'] if reminder else False}

    @Slot(str, result='QVariantMap')
    def deadlineData(self, node_id):
        return self._deadline_data(self.sourceNodeId(node_id))

    def _deadline_data(self, node_id):
        deadline = self.deadlines.get(node_id)
        return {'deadlineActive': deadline is not None,
                'deadlineStart': deadline['start'] if deadline else 0,
                'deadlineDuration': deadline['duration'] if deadline else 0}

    @Slot(str, int, result=bool)
    def setDeadline(self, node_id, minutes):
        node_id = self.sourceNodeId(node_id)
        if (self._find(node_id) is None or type(minutes) is not int
                or not 1 <= minutes <= 2147483647):
            return False
        return self._commit(lambda: self.deadlines.update({
            node_id: {'start': time.time(), 'duration': minutes * 60}}))

    @Slot(str)
    def clearDeadline(self, node_id):
        node_id = self.sourceNodeId(node_id)
        if node_id in self.deadlines:
            self._commit(lambda: self.deadlines.pop(node_id, None))

    def set_reminder(self, node_id, timestamp, send_notification=False, repeat=None):
        node_id = self.sourceNodeId(node_id)
        if self._find(node_id) is None:
            return False
        reminder = {'at': timestamp, 'send_notification': bool(send_notification)}
        if repeat:
            reminder['repeat'] = repeat.copy()
        return self._commit(lambda: self.reminders.update({node_id: reminder}))

    @Slot(str)
    def clearReminder(self, node_id):
        node_id = self.sourceNodeId(node_id)
        if node_id in self.reminders:
            self._commit(lambda: self.reminders.pop(node_id, None))

    def consume_reminder(self, node_id, now=None):
        """Delivery is not undoable; scrub this schedule from both history stacks."""
        reminder = self.reminders.pop(node_id, None)
        if reminder is None:
            return
        advanced = None
        if reminder.get('repeat'):
            advanced = dict(reminder, at=next_occurrence(reminder['repeat'], time.time() if now is None else now))
            self.reminders[node_id] = advanced
        for payload, _, _ in self._undo + self._redo:
            saved = payload.get('reminders', {})
            if saved.get(node_id) == reminder:
                if advanced:
                    saved[node_id] = copy.deepcopy(advanced)
                else:
                    saved.pop(node_id)
        self.sceneChanged.emit()
        self.changed.emit()

    def reveal_reminder(self, node_id):
        self._leave_calendar_for(node_id)
        source_id = self.sourceNodeId(node_id)
        node = next((n for n in self.view_root.walk() if n.id == node_id), None)
        if node is None:
            node = next((n for n in self.view_root.walk()
                         if _content(n).id == source_id), None)
        if node is None:
            if self.map.find(source_id) is None:
                return False
            self.set_scope()
            node = self._find(source_id)
        self.clearSearch()
        if node not in self._priority_nodes():
            self.setPriorityFilter(1.0)
        for ancestor in node.ancestors():
            ancestor.folded = False
        self.select(node.id)
        self.sceneChanged.emit()
        self.revealNode.emit(node.id)
        return True

    def _priority_data(self):
        """Project-wide priority thirds and top-three badges, independent of scope."""
        all_tabs = self._tabs.getAllTabs() if self._tabs is not None else []
        tabs = sorted((tab for tab in all_tabs if tab.include_in_priority_plot),
                      key=lambda tab: tab.priority_score)
        result = {}
        start = 0
        while start < len(tabs):
            end = start + 1
            score = tabs[start].priority_score
            while end < len(tabs) and tabs[end].priority_score == score:
                end += 1
            percentile = (start + end) / (2 * len(tabs))
            level = 1 if percentile < 1 / 3 else 3 if percentile >= 2 / 3 else 2
            for tab in tabs[start:end]:
                result[tab.id] = {'priorityScore': score, 'priorityLevel': level,
                                  'priorityRank': 0}
            start = end
        ranks = self._tabs.priorityRanks if self._tabs is not None else []
        for tab, rank in zip(all_tabs, ranks):
            if 1 <= rank <= 3:
                result[tab.id]['priorityRank'] = rank
        return result

    def _scope_scores(self, priorities):
        return [priorities[self._tab_id(n)]['priorityScore'] for n in self.view_root.walk()
                if self._tab_id(n) in priorities]

    @Property(float, notify=changed)
    def priorityFilter(self):
        return self._priority_filter

    @Property(bool, notify=changed)
    def priorityFilterEnabled(self):
        return bool(self._scope_scores(self._priority_data()))

    @Property(str, notify=changed)
    def priorityFilterText(self):
        scores = self._scope_scores(self._priority_data())
        if self._priority_filter == 1 or not scores:
            return 'All'
        cutoff = max(scores) + (min(scores) - max(scores)) * self._priority_filter
        return f'Score ≥ {cutoff:.3g}'

    def _priority_nodes(self, priorities=None):
        if self._priority_filter == 1:
            return set(self.view_root.walk())
        priorities = self._priority_data() if priorities is None else priorities
        scores = self._scope_scores(priorities)
        root = self.view_root
        if self._priority_filter == 1 or not scores:
            return set(root.walk())
        cutoff = max(scores) + (min(scores) - max(scores)) * self._priority_filter
        retained = {root}
        matching = {}
        for node in root.walk():
            if self._tab_id(node) is not None:
                data = priorities.get(self._tab_id(node))
                matching[node] = data is not None and data['priorityScore'] >= cutoff
            else:
                matching[node] = matching.get(node.parent, False)
            if matching[node]:
                retained.add(node)
        for node in list(retained):
            ancestor = node.parent
            while ancestor is not None and node is not root:
                retained.add(ancestor)
                if ancestor is root:
                    break
                ancestor = ancestor.parent
        return retained

    def _sync_filter_selection(self):
        if self._activity_filter and self._activity_node() is None:
            self._activity_filter = ''
        if self._priority_filter == 1 and not self.calendarFilterActive:
            if self._selected.startswith('calendar-day:'):
                self._set_selection([self.view_root.id])
            return
        if self._date_filter and self._selected == self.view_root.id:
            self._set_selection(self._selected_ids, self._selected)
        if self._is_date_root(self._selected):
            return
        if not self.priorityFilterEnabled:
            self._priority_filter = 1.0
        visible = self._layout()
        ids = [key for key in self._selected_ids if self._find(key) in visible]
        if self._selected in ids and ids == self._selected_ids:
            return
        node = self._find(self._selected)
        while node is not None and node not in visible:
            node = node.parent
        self._set_selection(ids or [(node or self.view_root).id], self._selected)

    @Slot(float)
    def setPriorityFilter(self, position):
        if not math.isfinite(position):
            return
        self._priority_filter = max(0.0, min(1.0, position)) if self.priorityFilterEnabled else 1.0
        self._sync_filter_selection()
        self.sceneChanged.emit()
        self.changed.emit()

    @staticmethod
    def _valid_plan_range(start, end):
        try:
            return (isinstance(start, str) and isinstance(end, str)
                    and date.fromisoformat(start).isoformat() == start
                    and date.fromisoformat(end).isoformat() == end and start <= end)
        except ValueError:
            return False

    @Property('QVariantList', notify=changed)
    def plannedGoals(self):
        return [dict(id='plan:' + key, nodeId=key, name=self.map.find(key).text,
                     color='#739ac5', **value)
                for key, value in self.plan_ranges.items() if self.map.find(key) is not None]

    @Slot(str, str, str, result=bool)
    def setGoalRange(self, goal_id, start, end):
        node_id = goal_id.removeprefix('plan:')
        if self.map.find(node_id) is None or not self._valid_plan_range(start, end):
            return False
        node_id = self.sourceNodeId(node_id)
        return self._commit(lambda: self.plan_ranges.update(
            {node_id: {'startDate': start, 'endDate': end}}))

    @Slot(str, result=bool)
    def clearGoalRange(self, goal_id):
        node_id = goal_id.removeprefix('plan:')
        return self._commit(lambda: self.plan_ranges.pop(node_id, None))

    @Property(str, notify=changed)
    def dateFilter(self):
        return self._date_filter

    @Property(str, notify=changed)
    def activityFilter(self):
        return self._activity_filter

    @Property(bool, notify=changed)
    def calendarFilterActive(self):
        return bool(self._date_filter or self._activity_filter)

    @Property(str, notify=changed)
    def calendarFilterText(self):
        if self._date_filter:
            return "Day: " + self._date_filter
        node = self._activity_node()
        return "Activity: " + node.text if node else ""

    def _activity_node(self, activity_id=None):
        activity_id = self._activity_filter if activity_id is None else activity_id
        if not activity_id:
            return None
        if activity_id.startswith('plan:'):
            return self.map.find(activity_id[5:])
        return next((self.map.find(key) for key, tab in self.links.items()
                     if tab == activity_id), None)

    @Slot()
    def clearCalendarFilter(self):
        if not self.calendarFilterActive:
            return
        self._date_filter = ''
        self._activity_filter = ''
        self._sync_filter_selection()
        self.sceneChanged.emit()
        self.changed.emit()

    def _leave_calendar_for(self, node_id):
        if not self.calendarFilterActive:
            return False
        node = self._find(node_id)
        # Restore normal folds, but never hide the navigation destination.
        if node is not None:
            for ancestor in node.ancestors():
                ancestor.folded = False
        self.clearCalendarFilter()
        return True

    @Slot(str)
    def setDateFilter(self, day):
        if day and not self._valid_plan_range(day, day):
            return
        if day:
            self.set_scope()
            self._priority_filter = 1.0
        self._activity_filter = ''
        self._date_filter = day
        self._sync_filter_selection()
        self.sceneChanged.emit()
        self.changed.emit()
        self.resetView.emit()

    @Slot(str)
    def setActivityFilter(self, activity_id):
        node = self._activity_node(activity_id)
        if node is None:
            return
        self.set_scope()
        self.clearSearch()
        self._priority_filter = 1.0
        self._date_filter = ''
        self._activity_filter = activity_id
        self._set_selection([node.id])
        self._record_node_visit(node)
        self.sceneChanged.emit()
        self.changed.emit()
        self.resetView.emit()
        self.revealNode.emit(node.id)

    def _date_nodes(self):
        root = self.view_root
        if not self.calendarFilterActive:
            return set(root.walk())
        if self._activity_filter:
            return set(root.walk())
        day = self._date_filter
        goals = {g['id']: g for g in self._tabs.scheduledGoals} if self._tabs else {}
        retained = {root}
        for node in root.walk():
            source_id = _content(node).id
            ranges = [self.plan_ranges.get(source_id, {}), goals.get(self._tab_id(node), {})]
            reminder = self.reminders.get(source_id, {})
            at = reminder.get('at')
            scheduled_at = self.plan_schedules.get(source_id, {}).get('at')
            matches = any(r.get('startDate', '~') <= day <= r.get('endDate', '') for r in ranges)
            if matches or any(value and datetime.fromtimestamp(value).date().isoformat() == day
                              for value in (at, scheduled_at)):
                retained.update(node.walk())
                ancestor = node.parent
                while ancestor is not None:
                    retained.add(ancestor)
                    ancestor = ancestor.parent
        return retained

    def _show_completion_checkbox(self, node, root):
        return (node is not root and node.parent is not None
                and _content(node.parent).id in self._measure_progress)

    def _layout(self, priorities=None):
        if priorities is None:
            priorities = self._priority_data()
        font = QFont()
        font.setPixelSize(14)
        metrics = QFontMetricsF(font)
        font.setBold(True)
        bold_metrics = QFontMetricsF(font)
        sizes = {}
        root = self.view_root
        bookmarks = set(self._bookmarks)

        def visible_nodes(node):
            yield node
            if not node.folded or self.calendarFilterActive:
                for child in node.children:
                    yield from visible_nodes(child)

        for node in visible_nodes(root):
            # Match the QML leading inset; ordinary nodes need no checkbox space.
            padding = 61.0
            if self._show_completion_checkbox(node, root) or _content(node).id in self._completed:
                padding += 27.0
            if node.children:
                padding += 22.0
            if node.note and node.note.strip():
                padding += 20.0
            if self._has_causal_diagram(_content(node).id):
                padding += 20.0
            if _content(node).id in bookmarks:
                padding += 20.0
            if (self._plan_placement(_content(node).id).get('status', 'unscheduled') != 'unscheduled'
                    or _content(node).id in self.plan_schedules):
                padding += 20.0
            if self._tab_id(node) in priorities:
                padding += 30.0
                if priorities[self._tab_id(node)]['priorityRank'] > 0:
                    padding += 30.0
            node_metrics = bold_metrics if node.style.bold else metrics
            width = max(110.0, min(380.0, node_metrics.horizontalAdvance(node.text) + padding))
            if _content(node).id in self.reminders:
                width = max(width, 210.0)
            sizes[node] = (width, 40.0 + (24.0 if _content(node).id in self.reminders else 0.0)
                           + (24.0 if _content(node).id in self._measure_progress else 0.0)
                           + (28.0 if _content(node).id in self.deadlines else 0.0))
        if self._date_filter:
            sizes[root] = (max(110.0, metrics.horizontalAdvance(self._date_filter) + 61.0), 40.0)
        if root.folded and not self.calendarFilterActive:
            width, height = sizes[root]
            return {root: Box(-width / 2, -height / 2, width, height)}
        # Layout only needs a root; keep the canonical tree's parent links intact.
        if self._priority_filter == 1 and not self.calendarFilterActive:
            return layout(SimpleNamespace(root=root), sizes)
        retained = self._date_nodes() if self.calendarFilterActive else self._priority_nodes(priorities)
        sides = assigned_sides(SimpleNamespace(root=root))
        projected = {node: copy.copy(node) for node in retained}
        for node, clone in projected.items():
            if self.calendarFilterActive:
                clone.folded = False
            clone.children = [projected[child] for child in node.children if child in retained]
            clone.parent = projected.get(node.parent)
            clone.side = sides.get(node, node.side)
        boxes = layout(SimpleNamespace(root=projected[root]),
                       {projected[node]: size for node, size in sizes.items() if node in retained})
        return {node: boxes[projected[node]] for node in sizes
                if node in projected and projected[node] in boxes}

    @Property('QVariantMap', notify=sceneChanged)
    def scene(self):
        # Nodes and edges describe the same layout; calculate it only once.
        priorities = self._priority_data()
        boxes = self._layout(priorities)
        return {'nodes': self._scene_nodes(boxes, priorities),
                'edges': self._scene_edges(boxes)}

    @Property('QVariantList', notify=sceneChanged)
    def nodes(self):
        priorities = self._priority_data()
        return self._scene_nodes(self._layout(priorities), priorities)

    def _scene_nodes(self, boxes, priorities):
        root = self.view_root
        bookmarks = set(self._bookmarks)
        return [{'id': n.id, 'sourceId': _content(n).id, 'isVirtualDateRoot': False,
                 'isReference': _placement(n).id in self.references, 'text': n.text,
                 'note': n.note or '', 'x': b.x, 'y': b.y,
                 'width': b.width, 'height': b.height, 'isTab': self._tab_id(n) is not None,
                 'hasNote': bool(n.note and n.note.strip()),
                 'hasCausalDiagram': self._has_causal_diagram(_content(n).id),
                 'folded': n.folded and not self.calendarFilterActive, 'hasChildren': bool(n.children), 'bold': bool(n.style.bold),
                 'isViewRoot': n is root, 'completed': _content(n).id in self._completed,
                 'showCompletionCheckbox': self._show_completion_checkbox(n, root),
                 'bookmarked': _content(n).id in bookmarks,
                 'measureProgress': _content(n).id in self._measure_progress,
                 'progressPercent': (math.floor(100 * sum(_content(child).id in self._completed for child in n.children)
                                                  / len(n.children) + 0.5) if n.children else 0),
                 **self._plan_data(_content(n).id),
                 **self._reminder_data(_content(n).id),
                 **self._deadline_data(_content(n).id),
                 **priorities.get(self._tab_id(n), {'priorityScore': None, 'priorityLevel': 0,
                                                       'priorityRank': 0}),
                 **({**self._date_root_data(), 'hasChildren': len(boxes) > 1}
                    if self._date_filter and n is root else {})}
                for n, b in boxes.items()]

    @Property('QVariantList', notify=sceneChanged)
    def edges(self):
        return self._scene_edges(self._layout())

    @staticmethod
    def _scene_edges(boxes):
        result = []
        for n, b in boxes.items():
            if n.parent in boxes:
                p = boxes[n.parent]
                right = b.x > p.x
                result.append({'x1': p.x + (p.width if right else 0), 'y1': p.center_y,
                               'x2': b.x + (0 if right else b.width), 'y2': b.center_y})
        return result

    @Property(bool, notify=changed)
    def canUndo(self):
        return bool(self._undo)

    @Property(bool, notify=changed)
    def canRedo(self):
        return bool(self._redo)

    @Property('QStringList', notify=changed)
    def selectedIds(self):
        return list(self._selected_ids)

    @Property('QStringList', notify=changed)
    def cutNodeIds(self):
        return [child.id for node in self._branch_roots(self._cut_ids) for child in node.walk()]

    @Property(bool, notify=changed)
    def canCut(self):
        return (bool(self._selected_ids) and not self._is_date_root(self._selected)
                and self.view_root.id not in self._selected_ids)

    @Property(bool, notify=changed)
    def canPaste(self):
        return bool(self._cut_ids) and not self._is_date_root(self._selected)

    def _clipboard_text(self):
        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return ''
        mime_data = clipboard.mimeData()
        if mime_data is None or not mime_data.hasText():
            return ''
        return mime_data.text() or ''

    def _clipboard_outline(self):
        text = self._clipboard_text()
        if not text.strip():
            return None
        entries = parse_opml_text(text)
        if entries is not None:
            return entries
        if looks_like_opml(text):
            return None
        return parse_text_hierarchy(text) or None

    def _export_node(self, node_id):
        node = self._find(node_id)
        if node is None:
            self.errorOccurred.emit('The branch to export no longer exists.')
        return node

    @Slot(str, result=bool)
    def copyBranchAsOpml(self, node_id):
        node = self._export_node(node_id)
        clipboard = QGuiApplication.clipboard()
        if node is None or clipboard is None:
            return False
        clipboard.setText(outline_to_opml(node, node.text or 'ActionDraw Branch'))
        return True

    @Slot(str, result=bool)
    def copyBranchAsText(self, node_id):
        node = self._export_node(node_id)
        clipboard = QGuiApplication.clipboard()
        if node is None or clipboard is None:
            return False
        clipboard.setText(outline_to_indented_text(node))
        return True

    @Slot(str, str, result=bool)
    def saveBranchAsOpml(self, node_id, output_path):
        node = self._export_node(node_id)
        if node is None:
            return False
        path_value = str(output_path or '')
        url = QUrl(path_value)
        if url.isLocalFile() or path_value.startswith('file:'):
            path_value = url.toLocalFile()
        if not path_value:
            self.errorOccurred.emit('No OPML export path was selected.')
            return False
        try:
            Path(path_value).write_text(
                outline_to_opml(node, node.text or 'ActionDraw Branch'),
                encoding='utf-8',
            )
        except (OSError, ValueError) as exc:
            self.errorOccurred.emit(f'Could not export OPML: {exc}')
            return False
        return True

    @Property(bool, notify=clipboardChanged)
    def canPasteClipboardText(self):
        return self._clipboard_outline() is not None

    @Property(bool, notify=changed)
    def canCreateTab(self):
        node = self._find(self._selected)
        return (self._tabs is not None and len(self._selected_ids) == 1
                and node is not None and _content(node) is not self.map.root
                and self._tab_id(node) is None)

    @Slot()
    def createTabFromSelected(self):
        """Promote a thought in place, retaining its branch and notes.

        Mindmap undo restores the thought, but never deletes project tabs: the
        created tab is reconciled back into the map as a separate root child.
        """
        if not self.canCreateTab:
            return
        self._promote_node(self._find(self._selected))

    @Slot(str, str, str, result=str)
    def createScheduledGoalFromNode(self, node_id, start, end):
        """Promote the captured node only after validating its date range."""
        node = self._find(node_id)
        if (self._tabs is None or node is None
                or _content(node) is self.map.root or self._tab_id(node) is not None):
            return ''
        start, end = self._tabs.normalizeGoalRange(start, end)
        if start is None:
            return ''
        return self._promote_node(node, start, end)

    def scheduleReminderSource(self, node_id, day):
        """Schedule the linked goal, or promote a reminder's thought in place."""
        node = self._find(node_id)
        goal_id = self._tab_id(node)
        if goal_id is not None:
            return goal_id if self._tabs.setGoalRange(goal_id, day, day) else ''
        return self.createScheduledGoalFromNode(node_id, day, day)

    def _promote_node(self, node, start=None, end=None):
        # addTab emits tabsChanged synchronously. Defer reconciliation until the
        # new tab is linked here, otherwise it would get a duplicate root node.
        self._creating_tab = True
        try:
            self._tabs.addTab(node.text)
        finally:
            self._creating_tab = False
        tab = self._tabs.getAllTabs()[-1]
        if start is not None:
            self._tabs.setGoalRange(tab.id, start, end)

        def mutate():
            self.links[_content(node).id] = tab.id
            if node.text != tab.name:
                node.text = tab.name

        self._commit(mutate)
        self.reconcile()
        self.revealNode.emit(node.id)
        return tab.id

    def _set_selection(self, ids, primary=None):
        if self._date_filter:
            ids = [self._date_root_id if key == self.view_root.id else key for key in ids]
            if primary == self.view_root.id:
                primary = self._date_root_id
            if len(ids) > 1:
                ids = [key for key in ids if key != self._date_root_id]
        self._selected_ids = list(dict.fromkeys(ids))
        # The initial root selection must not prevent Ctrl+clicking movable branches.
        if len(self._selected_ids) > 1 and self.view_root.id in self._selected_ids:
            self._selected_ids.remove(self.view_root.id)
        self._selected = primary if primary in self._selected_ids else next(iter(self._selected_ids), '')
        self._selection_anchor = self._selected

    def _selection_state(self):
        return self._selected, list(self._selected_ids), self._selection_anchor

    def _restore_selection(self, state):
        self._selected, self._selected_ids, self._selection_anchor = state

    @Slot(str)
    @Slot(str, str)
    def select(self, node_id, mode='replace'):
        if self._date_filter and node_id in (self._date_root_id, self.view_root.id):
            self._set_selection([self._date_root_id])
            self.changed.emit()
            return
        if not self._in_scope(self._find(node_id)):
            return
        anchor = self._selection_anchor
        if mode == 'toggle':
            ids = list(self._selected_ids)
            if node_id in ids:
                ids.remove(node_id)
            else:
                ids.append(node_id)
            self._set_selection(ids, node_id)
        elif mode == 'range':
            visible = self._layout()
            order = [node.id for node in self.view_root.walk() if node in visible]
            if anchor in order and node_id in order:
                start, end = sorted((order.index(anchor), order.index(node_id)))
                self._set_selection(order[start:end + 1], node_id)
                self._selection_anchor = anchor
            else:
                self._set_selection([node_id])
        elif mode == 'add':
            self._set_selection(self._selected_ids + [node_id], node_id)
            self._selection_anchor = anchor
        else:
            self._set_selection([node_id])
        if node_id in self._selected_ids:
            self._record_node_visit(self._find(node_id))
        self.changed.emit()

    def _branch_roots(self, ids):
        if not ids:
            return []
        selected = set(ids)
        return [node for node in self.view_root.walk() if node.id in selected and self._in_scope(node)
                and not any(parent.id in selected for parent in node.ancestors())]

    def _structural_roots(self, ids):
        roots = self._branch_roots(ids)
        unique = {}
        for node in roots:
            unique.setdefault(_placement(node), node)
        return [node for placement, node in unique.items()
                if not any(parent in unique for parent in placement.ancestors())]

    @Slot()
    def cutSelected(self):
        if not self.canCut:
            return
        self._cut_ids = [node.id for node in self._branch_roots(self._selected_ids)]
        self.changed.emit()

    @Slot(result=bool)
    def copySelected(self):
        """Copy the selected top-level branches as pasteable indented text."""
        roots = self._branch_roots(self._selected_ids)
        clipboard = QGuiApplication.clipboard()
        if not roots or clipboard is None:
            return False
        mime = QMimeData()
        mime.setText('\n'.join(outline_to_indented_text(node) for node in roots))
        records = []
        def record(node, depth):
            records.append({'level': depth, 'id': _content(node).id, 'text': node.text,
                            'note': node.note or '',
                            'bindings': copy.deepcopy(self.text_links.get(_content(node).id, {}))})
            for child in node.children:
                record(child, depth + 1)
        for root in roots:
            record(root, 0)
        mime.setData('application/x-actiondraw-mindmap-branches',
                     json.dumps({'project': self._clipboard_project, 'nodes': records}).encode())
        clipboard.setMimeData(mime)
        if self._cut_ids:
            self._cut_ids = []
            self.changed.emit()
        return True

    @Slot()
    def cancelCut(self):
        self._cut_ids = []
        self.changed.emit()

    @Slot(result=bool)
    def pasteSelected(self):
        target = self._find(self._selected)
        if self._cut_ids:
            roots = self._structural_roots(self._cut_ids)
            if not self._in_scope(target) or not roots or self.view_root in roots:
                return False
            if any(node is target or node in target.ancestors() for node in roots):
                self.errorOccurred.emit('Choose a destination outside the cut branches.')
                return False

            def move_cut_branches():
                for node in roots:
                    node.move_to(target)
                target.folded = False
                self._set_selection([node.id for node in roots])

            if self._commit(move_cut_branches):
                self.cancelCut()
                self.revealNode.emit(self._selected)
                return True
            return False

        if not self._in_scope(target):
            return False
        mime = QGuiApplication.clipboard().mimeData()
        if mime and mime.hasFormat('application/x-actiondraw-mindmap-branches'):
            try:
                data = json.loads(bytes(mime.data('application/x-actiondraw-mindmap-branches')))
                if data.get('project') == self._clipboard_project:
                    return self._paste_markdown_branches(target, data['nodes'])
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
        text = self._clipboard_text()
        entries = parse_opml_text(text)
        if entries is None:
            if looks_like_opml(text):
                self.errorOccurred.emit('Clipboard contains malformed or empty OPML.')
                return False
            entries = parse_text_hierarchy(text)
        if not entries:
            return False

        created_roots = []

        def import_outline():
            target.folded = False
            parents = []
            for entry in entries:
                level = min(max(0, int(entry['level'])), len(parents))
                del parents[level:]
                parent = target if level == 0 else parents[level - 1]
                side = 'right' if parent is self.view_root else None
                node = parent.add_child(str(entry['text']).strip(), side=side)
                parents.append(node)
                if level == 0:
                    created_roots.append(node)
            self._set_selection([node.id for node in created_roots], created_roots[0].id)

        if not self._commit(import_outline):
            return False
        self.revealNode.emit(created_roots[0].id)
        return True

    def _paste_markdown_branches(self, target, records):
        created = []
        def mutate():
            parents, mapping, pending = [], {}, []
            target.folded = False
            for record in records:
                level = min(max(0, int(record['level'])), len(parents))
                del parents[level:]
                parent = target if level == 0 else parents[level - 1]
                node = parent.add_child(record['text'], note=record['note'] or None,
                                        side='right' if parent is self.view_root else None)
                parents.append(node)
                mapping.setdefault(record['id'], _content(node).id)
                pending.append((node, copy.deepcopy(record['bindings'])))
                if level == 0:
                    created.append(node.id)
            for node, fields in pending:
                for bindings in fields.values():
                    for binding in bindings:
                        binding['target'] = mapping.get(binding['target'], binding['target'])
                if fields:
                    self.text_links[_content(node).id] = fields
            if created:
                self._set_selection(created, created[0])
        if not records or not self._commit(mutate):
            return False
        self.revealNode.emit(self._selected)
        return True

    @Slot(str)
    @Slot(str, bool)
    def navigate(self, direction, extend=False):
        """Follow the tree horizontally and nearby visible nodes vertically."""
        if direction not in ('left', 'right', 'up', 'down'):
            return
        boxes = self._layout()
        current = self._find(self._selected)
        while current is not None and current not in boxes:
            current = current.parent
        current = current or self.view_root
        if self._display_id(current) != self._selected:
            self.select(current.id, 'add' if extend else 'replace')
            self.revealNode.emit(self._display_id(current))
            return
        origin = boxes[current]
        if direction in ('left', 'right'):
            if current is self.view_root:
                root_center = origin.x + origin.width / 2
                target = None if current.folded and not self.calendarFilterActive else next(
                    (child for child in current.children if child in boxes
                     and ((boxes[child].x + boxes[child].width / 2 < root_center)
                          == (direction == 'left'))), None)
            else:
                parent = current.parent
                parent_center = boxes[parent].x + boxes[parent].width / 2
                on_left = origin.x + origin.width / 2 < parent_center
                toward_parent = direction == ('right' if on_left else 'left')
                if toward_parent:
                    target = parent
                else:
                    target = (next((child for child in current.children if child in boxes), None)
                              if not current.folded or self.calendarFilterActive else None)
            if target is not None:
                self.select(target.id, 'add' if extend else 'replace')
            self.revealNode.emit(self._selected)
            return
        ranked = []
        for node, box in boxes.items():
            dx = box.x + box.width / 2 - origin.x - origin.width / 2
            dy = box.center_y - origin.center_y
            primary, perpendicular = {
                'up': (-dy, abs(dx)), 'down': (dy, abs(dx)),
            }[direction]
            if primary <= 1.0:
                continue
            ranked.append((primary + perpendicular * 0.35, perpendicular / primary,
                           box.x, node.id))
        if ranked:
            self.select(min(ranked)[-1], 'add' if extend else 'replace')
        self.revealNode.emit(self._selected)

    def _commit(self, mutation, tab_state=None):
        self._last_commit_error = ""
        before = self.to_dict()
        previous_ids = {n.id for n in self.map.walk()}
        selected = self._selection_state()
        try:
            mutation()
            self.map.validate()
            self._prune_references()
            self._validate_references(self.map, self.links, self.references)
            live = {n.id for n in self.map.walk()}
            self.text_links = {key: value for key, value in self.text_links.items() if key in live}
            markdown.validate_bindings(self.text_links, self.map)
            self._completed.intersection_update(live)
            self._measure_progress.intersection_update(live)
            self._bookmarks = [key for key in self._bookmarks if key in live]
            self.plan_schedules = {key: value for key, value in self.plan_schedules.items() if key in live}
            self.plan_ranges = {key: value for key, value in self.plan_ranges.items() if key in live}
            self.reminders = {key: value for key, value in self.reminders.items() if key in live}
            self.deadlines = {key: value for key, value in self.deadlines.items() if key in live}
            self.causal_diagrams = {key: value for key, value in self.causal_diagrams.items() if key in live}
            self._kanban = {key: value for key, value in self._kanban.items()
                            if key in live and key not in self.links}
        except (ValueError, IndexError) as exc:
            self._last_commit_error = str(exc)
            self.map, self.links = self.decode(before)
            self.references = dict(before.get('tab_references', {}))
            self.text_links = markdown.note_bindings(before.get('text_links', {}))
            self._completed = set(before.get('completed', []))
            self._measure_progress = set(before.get('measure_progress', []))
            self.reminders = copy.deepcopy(before.get('reminders', {}))
            self.deadlines = copy.deepcopy(before.get('deadlines', {}))
            self._bookmarks = list(before.get('bookmarks', []))
            self._kanban = copy.deepcopy(before.get('kanban', {}))
            self.plan_schedules = copy.deepcopy(before.get('plan_schedules', {}))
            self.plan_ranges = copy.deepcopy(before.get('plan_ranges', {}))
            self.causal_diagrams = copy.deepcopy(before.get('causal_diagrams', {}))
            self._restore_selection(selected)
            self.errorOccurred.emit(str(exc))
            self.changed.emit()
            return False
        if self.to_dict() != before:
            self._undo.append((before, selected, tab_state))
            del self._undo[:-100]
            self._redo.clear()
        valid_selection = [key for key in self._selected_ids if self._in_scope(self._find(key))]
        self._set_selection(valid_selection or [self.view_root.id])
        retained = self._priority_nodes()
        retained_ids = {_placement(node).id for node in retained}
        if any(n.id not in previous_ids and n.id not in retained_ids
               for n in self.map.walk()):
            self._priority_filter = 1.0
        if self._date_filter:
            retained = self._date_nodes()
            inserted = [self._find(key) for key in self._selected_ids
                        if key not in previous_ids]
            if any(node is not None and node not in retained for node in inserted):
                # Keep insertion focused on the new thought, not its nearest
                # visible ancestor (which the name editor would then rename).
                self._date_filter = ''
                for node in inserted:
                    if node is not None:
                        for ancestor in node.ancestors():
                            ancestor.folded = False
        self._sync_filter_selection()
        self.sceneChanged.emit()
        self.changed.emit()
        if (before.get('kanban', {}) != self._kanban
                or before.get('plan_schedules', {}) != self.plan_schedules):
            self._notify_plan()
        return True

    def add_siblings(self, parent_id, titles):
        """Append actions vertically under one parent as a single undoable edit."""
        parent = self._find(parent_id)
        if parent is None or not self._in_scope(parent) or not titles:
            return []
        if any(not isinstance(title, str) or not title.strip() for title in titles):
            return []
        created = []

        def mutate():
            parent.folded = False
            for title in titles:
                # Keep the group together when the parent is the scoped view root.
                created.append(parent.add_child(title.strip(), side='right').id)
            self._set_selection([created[0]])

        if not self._commit(mutate):
            return []
        self.revealNode.emit(created[0])
        return created

    @contextmanager
    def independent_view(self, node_id=None):
        """Use explicit remote targets without changing desktop navigation.

        Synchronous GUI-thread scope only. Content and undo history stay shared;
        temporary selection/scope signals and reveal requests are suppressed.
        """
        scope = self._scope_tab
        selection = self._selection_state()
        cut, query, priority = list(self._cut_ids), self._search_query, self._priority_filter
        date_filter = self._date_filter
        activity_filter = self._activity_filter
        was_blocked = self.blockSignals(True)
        try:
            self._scope_tab = None
            self._search_query = ''
            self._date_filter = ''
            self._activity_filter = ''
            self._priority_filter = 1.0
            self._cut_ids = []
            if node_id is not None:
                if self._find(node_id) is None:
                    raise ValueError('This node no longer exists.')
                self._set_selection([node_id])
            yield
        finally:
            self._scope_tab = scope if scope in self.links.values() else None
            self._search_query, self._priority_filter = query, priority
            self._date_filter = date_filter
            self._activity_filter = activity_filter
            if self._activity_filter and self._activity_node() is None:
                self._activity_filter = ''
            self._cut_ids = [key for key in cut if self._find(key)]
            self._restore_selection(selection)
            valid = [key for key in self._selected_ids if self._in_scope(self._find(key))]
            if valid != self._selected_ids:
                self._set_selection(valid or [self.view_root.id])
            self.blockSignals(was_blocked)

    def editNode(self, node_id, text, note, bindings=None):
        node = self._find(node_id)
        if node is None:
            return False
        tab_id = self._tab_id(node)
        tab_state = None
        if tab_id is not None:
            text = text.strip()
            if not text:
                self.errorOccurred.emit('Enter a goal name.')
                return False
            index = self._tabs.goalIndex(tab_id)
            old_name = self._tabs.getTabSummary(index)['name']
            if old_name != text:
                tab_state = {'names': {tab_id: old_name}}

        def mutate():
            if tab_state:
                self._tabs.renameTab(index, text)
            old_note = node.note or ""
            node.text = text
            node.note = note or None
            if bindings is None:
                self._update_text_bindings(_content(node), old_note)
            else:
                if any(bindings.values()):
                    self.text_links[_content(node).id] = copy.deepcopy(bindings)
                else:
                    self.text_links.pop(_content(node).id, None)

        self._changing_tabs = True
        try:
            result = self._commit(mutate, tab_state)
            if not result and tab_state:
                self._exchange_history_tabs(tab_state)
        finally:
            self._changing_tabs = False
        return result

    def importBranchText(self, node_id, text):
        target = self._find(node_id)
        if target is None:
            return False
        entries = parse_opml_text(text)
        if entries is None:
            if looks_like_opml(text):
                raise ValueError('Malformed or empty OPML.')
            entries = parse_text_hierarchy(text)
        if not entries:
            return False
        def mutate():
            parents = []
            for entry in entries:
                level = min(max(0, int(entry['level'])), len(parents))
                del parents[level:]
                parent = target if level == 0 else parents[level - 1]
                parents.append(parent.add_child(entry['text']))
        return self._commit(mutate)

    @Slot(bool, result=bool)
    def addThought(self, sibling=False):
        if self._is_date_root(self._selected):
            return self._create_day_activity('New thought')
        parent = self._find(self._selected) or self.view_root
        if sibling and parent is not self.view_root and parent.parent:
            parent = parent.parent
        def mutate():
            parent.folded = False
            self._set_selection([parent.add_child('New thought').id])
        if not self._commit(mutate):
            return False
        self.revealNode.emit(self._selected)
        return True

    @Slot(str, str, result=bool)
    def addChildNamed(self, node_id, title):
        if self._is_date_root(node_id):
            return self._create_day_activity(title)
        parent = self._find(node_id)
        title = title.strip()
        if parent is None or not title:
            return False
        def mutate():
            parent.folded = False
            self._set_selection([parent.add_child(title).id])
        result = self._commit(mutate)
        if result is False:
            return False
        self.revealNode.emit(self._selected)
        return True

    @Slot(float, float, result=bool)
    def addThoughtAt(self, x, y):
        """Infer a parent and insertion position from a visible canvas point."""
        if not math.isfinite(x) or not math.isfinite(y):
            return False
        boxes = self._layout()
        if any(b.x <= x <= b.x + b.width and b.y <= y <= b.y + b.height
               for b in boxes.values()):
            return False
        sides = assigned_sides(SimpleNamespace(root=self.view_root))
        groups = {}
        for node in boxes:
            if node is not self.view_root:
                groups.setdefault((node.parent, sides[node]), []).append(node)

        gaps = []
        for (parent, side), siblings in groups.items():
            for upper, lower in zip(siblings, siblings[1:]):
                a, b = boxes[upper], boxes[lower]
                left, right = min(a.x, b.x), max(a.x + a.width, b.x + b.width)
                top, bottom = a.y + a.height, b.y
                if left <= x <= right and top < y < bottom:
                    distance = (x - (left + right) / 2) ** 2 + (y - (top + bottom) / 2) ** 2
                    gaps.append((distance, parent, side, parent.children.index(lower)))
        if gaps:
            _, parent, side, index = min(gaps, key=lambda gap: gap[0])
        else:
            def distance(node):
                b = boxes[node]
                return max(b.x - x, 0, x - b.x - b.width) ** 2 + max(b.y - y, 0, y - b.y - b.height) ** 2

            nearest = min(boxes, key=distance)
            b = boxes[nearest]
            side = sides.get(nearest, 'left' if x < b.x + b.width / 2 else 'right')
            outward = x < b.x if side == 'left' else x > b.x + b.width
            parent = nearest if nearest is self.view_root or outward else nearest.parent
            siblings = groups.get((parent, side), [])
            following = next((n for n in siblings if boxes[n].center_y > y), None)
            index = (parent.children.index(following) if following else
                     parent.children.index(siblings[-1]) + 1 if siblings else len(parent.children))

        if self._date_filter and parent is self.view_root:
            return self._create_day_activity('New thought')

        def mutate():
            # Inserting a branch must not rebalance existing automatic sides.
            for branch in self.view_root.children:
                branch.side = sides[branch]
            parent.folded = False
            node = parent.add_child('New thought', side=side)
            node.move_to(parent, index)
            self._set_selection([node.id])

        if not self._commit(mutate):
            return False
        self.revealNode.emit(self._selected)
        return True

    @Slot(str, bool, result=bool)
    def addSiblingRelative(self, node_id, before):
        target = self._find(node_id)
        if not self._in_scope(target) or target is self.view_root:
            return False
        parent = target.parent
        index = parent.children.index(target) + (0 if before else 1)
        sides = assigned_sides(SimpleNamespace(root=self.view_root))

        def mutate():
            for branch in self.view_root.children:
                branch.side = sides[branch]
            parent.folded = False
            node = parent.add_child('New thought', side=sides[target])
            node.move_to(parent, index)
            self._set_selection([node.id])

        if not self._commit(mutate):
            return False
        self.clearSearch()
        self.revealNode.emit(self._selected)
        return True

    @Slot()
    def toggleBold(self):
        nodes = [self._find(key) for key in self._selected_ids]
        nodes = list(dict.fromkeys(_content(node) for node in nodes if self._in_scope(node)))
        if not nodes:
            return
        bold = not all(node.style.bold for node in nodes)

        def mutate():
            for node in nodes:
                node.style.bold = bold
                node.touch()

        self._commit(mutate)

    def _resolve_text_name(self, name):
        matches = [n.id for n in self.map.walk()
                   if n.id not in self.references and n.text == name]
        return matches[0] if len(matches) == 1 else None

    def _update_text_bindings(self, node, old_note):
        previous = self.text_links.get(node.id, {}).get('note', [])
        bindings = markdown.reconcile(old_note, node.note or '', previous, self._resolve_text_name)
        if bindings:
            self.text_links[node.id] = {'note': bindings}
        else:
            self.text_links.pop(node.id, None)

    @Slot(str, result='QVariantList')
    def searchNodeLinks(self, query):
        query = query.strip().casefold()
        results = []
        for node in self.map.walk():
            if node.id in self.references:
                continue
            name = node.text
            path = ' / '.join(n.text for n in reversed(list(node.ancestors())))
            if query and query not in name.casefold() and query not in path.casefold():
                continue
            rank = 0 if name.casefold() == query else 1 if name.casefold().startswith(query) else 2
            results.append((rank, name.casefold(), path, node.id, name))
        return [{'id': key, 'name': name, 'path': path}
                for _, _, path, key, name in sorted(results)]

    @Slot(str, result=bool)
    def revealTextLink(self, target):
        if self.map.find(target) is None:
            self.errorOccurred.emit('This linked node no longer exists.')
            return False
        return self.reveal_reminder(target)

    @Property(bool, notify=editorVisibleChanged)
    def editorVisible(self):
        return self._node_editor is not None and self._node_editor.isVisible()

    @Slot()
    def closeNodeEditor(self):
        if self._node_editor is not None:
            self._node_editor.reject()

    def node_editor(self):
        from .mindmap_node_editor import MindMapNodeEditor
        if self._node_editor is None:
            self._node_editor = MindMapNodeEditor(self)
            self._node_editor.finished.connect(lambda _: self.editorVisibleChanged.emit())
            self.destroyed.connect(self._node_editor.deleteLater)
        return self._node_editor

    @Slot()
    @Slot(bool)
    def openNodeEditor(self, new_node=False):
        node = self._find(self._selected)
        if node is None or self._is_date_root(self._selected):
            return
        self.node_editor()
        self._node_editor.open_node(_content(node), new_node=new_node)
        self.editorVisibleChanged.emit()

    @Slot(str, str)
    def editSelected(self, text, note):
        self.editNode(self._selected, text, note)

    def _apply_fold_states(self, states):
        # Reference occurrences can share the same persisted placement.
        states = {node.id: (node, folded) for node, folded in states}
        if not any(node.folded != folded for node, folded in states.values()):
            return

        def mutate():
            for node, folded in states.values():
                node.folded = folded
            visible = self._layout()
            ids = []
            primary = None
            for key in self._selected_ids:
                node = self._find(key)
                while node is not None and node not in visible:
                    node = node.parent
                key_visible = (node or self.view_root).id
                ids.append(key_visible)
                if key == self._selected:
                    primary = key_visible
            self._set_selection(ids, primary)

        self._commit(mutate)

    @Slot(str)
    def toggleNodeFold(self, node_id):
        node = self._find(node_id)
        if self._in_scope(node) and node.children:
            self._apply_fold_states([(_placement(node), not node.folded)])

    @Slot()
    def toggleFold(self):
        self.toggleNodeFold(self._selected)

    @Slot()
    def foldAll(self):
        root = self.view_root
        self._apply_fold_states([(_placement(node), node is not root)
                                 for node in root.walk() if node.children])

    @Slot()
    def unfoldAll(self):
        self._apply_fold_states([(_placement(node), False)
                                 for node in self.view_root.walk() if node.children])

    @Slot()
    def deleteSelected(self):
        roots = self._structural_roots(self._selected_ids)
        if not roots:
            return
        if self.view_root in roots and not (
                self._activity_filter and _placement(self.view_root).parent is not None):
            return
        self._delete_roots(roots)

    @Slot(str, result=bool)
    def deleteNode(self, node_id):
        """Delete a calendar source independently of the current view or selection."""
        node = self.map.find(self.sourceNodeId(node_id))
        if node is None or node is self.map.root:
            return False
        return self._delete_roots([node])

    def _delete_roots(self, roots):
        placements = [_placement(node) for node in roots]
        parent_id = (roots[0].parent or placements[0].parent).id
        removed_ids = {n.id for node in placements for n in node.walk()}
        tab_ids = {self.links[key] for key in removed_ids if key in self.links}
        tab_state = None
        if tab_ids:
            if self.exchange_tabs is None:
                self.errorOccurred.emit('Goal deletion requires a project manager.')
                return False
            self._changing_tabs = True
            try:
                tab_state = self.exchange_tabs({'ids': tab_ids, 'tabs': []})
            except ValueError as exc:
                self.errorOccurred.emit(str(exc))
                return False
            finally:
                self._changing_tabs = False
        def mutate():
            if self._activity_node() is not None and self._activity_node().id in removed_ids:
                self._activity_filter = ''
            self._set_selection([parent_id])
            for key in removed_ids:
                self.links.pop(key, None)
            for node in placements:
                node.remove()
        if self._commit(mutate, tab_state):
            self._cut_ids = [key for key in self._cut_ids if self._find(key)]
            self._view_selections = {key: value for key, value in self._view_selections.items()
                                     if key not in tab_ids}
            self.changed.emit()
            return True
        return False

    def _move_destination(self, node, target, placement, forbidden=None):
        """Validate both previews and commits without mutating the tree."""
        if (placement not in ('before', 'after', 'child')
                or not self._in_scope(node) or not self._in_scope(target)
                or node is self.view_root or _placement(node) is _placement(target)):
            return None
        if placement != 'child' and target is self.view_root:
            return None
        parent = target if placement == 'child' else target.parent
        forbidden = self._parent_forbidden(_placement(node)) if forbidden is None else forbidden
        if parent is None or _content(parent).id in forbidden:
            return None
        children = _content(parent).children
        same_parent = _placement(node).parent is _content(parent)
        index = len(children) if placement == 'child' else children.index(_placement(target)) + (placement == 'after')
        old_index = children.index(_placement(node)) if same_parent else -1
        if same_parent and old_index < index:
            index -= 1
        if same_parent and old_index == index:
            sides = assigned_sides(SimpleNamespace(root=self.view_root))
            if placement == 'child' or sides.get(node) == sides.get(target):
                return None
        return parent, index

    @Slot(str, str, str, result=bool)
    def moveNode(self, node_id, target_id, placement):
        node, target = self._find(node_id), self._find(target_id)
        destination = self._move_destination(node, target, placement)
        if destination is None:
            parent = target if placement == 'child' else target.parent if target else None
            if (node is not None and target is not None and node is not target
                    and parent is not None and _content(parent).id in self._parent_forbidden(_placement(node))):
                self.errorOccurred.emit('Moving the node there would create a cycle.')
            return False
        parent, index = destination
        sides = assigned_sides(SimpleNamespace(root=self.view_root))
        def mutate():
            for branch in self.view_root.children:
                branch.side = sides[branch]
            node.side = sides.get(target, sides.get(node))
            node.move_to(parent, index)
            parent.folded = False
            self._set_selection([node.id])
        if self._commit(mutate):
            self.revealNode.emit(node.id)
            return True
        return False

    @Slot()
    def clearDropTargets(self):
        self._drop_cache = None

    def _drop_regions(self, node_id, zoom, reorder):
        # World-space regions, cached until the scene or drag session changes.
        key = (node_id, zoom, reorder)
        if self._drop_cache is not None and self._drop_cache[0] == key:
            return self._drop_cache[1]
        source = self._find(node_id)
        boxes = self._layout()
        regions = []
        if source not in boxes or source is self.view_root:
            self._drop_cache = (key, regions)
            return regions
        sides = assigned_sides(SimpleNamespace(root=self.view_root))
        forbidden = self._parent_forbidden(_placement(source))
        padding = 16 / zoom
        groups = {}
        for node in boxes:
            if node is not self.view_root and _placement(node).id not in forbidden:
                groups.setdefault((node.parent, sides.get(node)), []).append(node)

        def add(target, placement, bounds, line_y=None, priority=1, block_invalid=False):
            valid = self._move_destination(source, target, placement, forbidden) is not None
            if not valid and not block_invalid:
                return
            box = boxes[target]
            regions.append(dict(targetId=target.id, placement=placement,
                                x=box.x, y=box.y if line_y is None else line_y,
                                width=box.width, height=box.height if placement == 'child' else 0,
                                label=('Add child to ' if placement == 'child' else
                                       'Insert before ' if placement == 'before' else 'Insert after ') + target.text,
                                bounds=bounds, priority=priority, valid=valid))

        if reorder:
            siblings = groups.get((source.parent, sides.get(source)), [])
            for i in range(len(siblings) + 1):
                if not siblings:
                    break
                target = siblings[i] if i < len(siblings) else siblings[-1]
                placement = 'before' if i < len(siblings) else 'after'
                top = boxes[siblings[i-1]].center_y if i else -1e12
                bottom = boxes[siblings[i]].center_y if i < len(siblings) else 1e12
                line = ((boxes[siblings[i-1]].y + boxes[siblings[i-1]].height + boxes[siblings[i]].y) / 2
                        if 0 < i < len(siblings) else
                        boxes[target].y - padding / 2 if i == 0 else boxes[target].y + boxes[target].height + padding / 2)
                add(target, placement, [-1e12, top, 1e12, bottom], line)
        else:
            for node, box in boxes.items():
                if node is source:
                    continue
                if _placement(node).id in forbidden:
                    # A descendant must not expose an ancestor's gap behind it.
                    regions.append(dict(bounds=[box.x, box.y, box.x+box.width, box.y+box.height],
                                        priority=-1, y=box.y, valid=False))
                    continue
                add(node, 'child', [box.x, box.y + box.height * .25,
                                    box.x + box.width, box.y + box.height * .75], priority=0, block_invalid=True)
            for siblings in groups.values():
                for i, node in enumerate(siblings):
                    box = boxes[node]
                    prev = boxes[siblings[i-1]] if i else None
                    following = boxes[siblings[i+1]] if i + 1 < len(siblings) else None
                    top = (prev.y + prev.height + box.y) / 2 if prev else box.y - padding / 2
                    bottom = (box.y + box.height + following.y) / 2 if following else box.y + box.height + padding / 2
                    add(node, 'before', [box.x-padding, box.y-padding if prev is None else box.y,
                                        box.x+box.width+padding, box.y+box.height*.25], top, block_invalid=True)
                    add(node, 'after', [box.x-padding, box.y+box.height*.75,
                                       box.x+box.width+padding, box.y+box.height+(padding if following is None else 0)], bottom, block_invalid=True)
                    if prev and prev.y + prev.height < box.y:
                        add(node, 'before', [min(prev.x, box.x)-padding, prev.y+prev.height,
                                            max(prev.x+prev.width, box.x+box.width)+padding, box.y], top, 2)
        self._drop_cache = (key, regions)
        return regions

    @Slot(str, float, float, float, bool, str, str, result='QVariantMap')
    def resolveDropTarget(self, node_id, x, y, zoom, reorder, previous_id, previous_placement):
        if not all(math.isfinite(v) for v in (x, y, zoom)) or zoom <= 0:
            return {}
        regions = self._drop_regions(node_id, zoom, reorder)
        def contains(region, margin=0):
            left, top, right, bottom = region['bounds']
            return left-margin <= x <= right+margin and top-margin <= y <= bottom+margin
        hits = [r for r in regions if contains(r)]
        if not hits:
            return {}
        hit = min(hits, key=lambda r: (r['priority'], abs(y-r['y'])))
        if not hit['valid']:
            return {}
        if hit['placement'] != 'child':
            previous = next((r for r in regions if r['valid'] and r['targetId'] == previous_id
                             and r['placement'] == previous_placement and contains(r, 6 / zoom)), None)
            if previous is not None:
                hit = previous
        return {k: v for k, v in hit.items() if k not in ('bounds', 'priority', 'valid')}

    @Slot(str)
    def setSide(self, side):
        node = self._find(self._selected)
        if node and node.parent is self.view_root and side in ('left', 'right'):
            if self._commit(lambda: setattr(node, 'side', side)):
                self.revealNode.emit(node.id)

    def _reorder_context(self, node_id):
        node = self._find(node_id)
        boxes = self._layout()
        if node is self.view_root or node not in boxes or node.parent is None:
            return None, [], boxes
        sides = assigned_sides(SimpleNamespace(root=self.view_root))
        siblings = [n for n in node.parent.children
                    if n in boxes and sides.get(n) == sides.get(node)]
        return node, siblings, boxes

    @Slot(str, int, result=bool)
    def canReorderNode(self, node_id, direction):
        node, siblings, _ = self._reorder_context(node_id)
        return (node is not None and direction in (-1, 1)
                and 0 <= siblings.index(node) + direction < len(siblings))

    def _reorder(self, node, siblings, index):
        old_index = siblings.index(node)
        if index == old_index:
            return
        target = siblings[index]
        sides = assigned_sides(SimpleNamespace(root=self.view_root))

        def mutate():
            # Freeze the current root-branch sides before order changes can
            # influence the layout's automatic balancing.
            for branch in self.view_root.children:
                branch.side = sides[branch]
            parent = node.parent
            insertion = parent.children.index(target) + (index > old_index)
            if parent.children.index(node) < insertion:
                insertion -= 1
            node.move_to(parent, insertion)
            self._set_selection([node.id])

        if self._commit(mutate):
            self.revealNode.emit(node.id)

    @Slot(str, int)
    def reorderNode(self, node_id, direction):
        node, siblings, _ = self._reorder_context(node_id)
        if node is None or direction not in (-1, 1):
            return
        index = siblings.index(node) + direction
        if 0 <= index < len(siblings):
            self._reorder(node, siblings, index)

    @Slot(str, float)
    def reorderNodeAt(self, node_id, center_y):
        node, siblings, boxes = self._reorder_context(node_id)
        if node is None:
            return
        index = sum(boxes[n].center_y < center_y for n in siblings if n is not node)
        self._reorder(node, siblings, index)

    def _exchange_history_tabs(self, state):
        # Renames exchange only names so later changes to goal content survive.
        if 'names' not in state:
            return self.exchange_tabs(state)
        inverse = {}
        for tab_id, name in state['names'].items():
            index = self._tabs.goalIndex(tab_id)
            if index >= 0:
                inverse[tab_id] = self._tabs.getTabSummary(index)['name']
                self._tabs.renameTab(index, name)
        return {'names': inverse}

    def _restore(self, source, destination):
        if not source:
            return
        payload, selection, tab_state = source[-1]
        if 'causal_owner' in payload:
            # Attachment-only entries share the global history ordering without
            # serializing or restoring unrelated map topology and metadata.
            key = payload['causal_owner']
            destination.append(({'causal_owner': key,
                                 'causal_state': copy.deepcopy(self.causal_diagrams.get(key))},
                                self._selection_state(), None))
            del destination[:-100]
            source.pop()
            badge = self._has_causal_diagram(key)
            state = payload['causal_state']
            if state is None:
                self.causal_diagrams.pop(key, None)
            else:
                self.causal_diagrams[key] = copy.deepcopy(state)
            self._restore_selection(selection)
            valid = [node_id for node_id in self._selected_ids
                     if self._in_scope(self._find(node_id))]
            self._set_selection(valid or [self.view_root.id])
            self._cut_ids = []
            if badge != self._has_causal_diagram(key):
                self.sceneChanged.emit()
            self.changed.emit()
            self.historyRestored.emit()
            return
        inverse = None
        if tab_state is not None:
            self._changing_tabs = True
            try:
                inverse = self._exchange_history_tabs(tab_state)
            except ValueError as exc:
                self.errorOccurred.emit(str(exc))
                return
            finally:
                self._changing_tabs = False
        destination.append((copy.deepcopy(self.to_dict()), self._selection_state(), inverse))
        del destination[:-100]
        source.pop()
        self._restore_selection(selection)
        self._cut_ids = []
        self.map, self.links = self.decode(payload)
        self.references = dict(payload.get('tab_references', {}))
        self.text_links = markdown.note_bindings(payload.get('text_links', {}))
        self._completed = set(payload.get('completed', []))
        self._measure_progress = set(payload.get('measure_progress', []))
        self.reminders = copy.deepcopy(payload.get('reminders', {}))
        self.deadlines = copy.deepcopy(payload.get('deadlines', {}))
        self._bookmarks = list(payload.get('bookmarks', []))
        self._kanban = copy.deepcopy(payload.get('kanban', {}))
        self.plan_schedules = copy.deepcopy(payload.get('plan_schedules', {}))
        self.plan_ranges = copy.deepcopy(payload.get('plan_ranges', {}))
        self.causal_diagrams = copy.deepcopy(payload.get('causal_diagrams', {}))
        if tab_state is not None:
            live = {tab.id for tab in self._tabs.getAllTabs()}
            self._view_selections = {key: value for key, value in self._view_selections.items()
                                     if key is None or key in live}
            if self._scope_tab is not None and self._scope_tab not in live:
                self.set_scope()
        self.reconcile()
        self.historyRestored.emit()

    @Slot()
    def undo(self):
        self._restore(self._undo, self._redo)

    @Slot()
    def redo(self):
        self._restore(self._redo, self._undo)

    @Slot(str)
    def activate(self, node_id):
        tab_id = self._tab_id(self._find(node_id))
        if tab_id and not (self.tabScoped and node_id == self.view_root.id):
            self.tabActivated.emit(tab_id)


def _project_field(name):
    """Forward replacements as well as mutations, including undo and rollback."""
    return property(lambda view: getattr(view._project, name),
                    lambda view, value: setattr(view._project, name, value))


class _FocusView(MindMapController):
    """A window-local viewport and editor over the project's live document."""

    invalidated = Signal()
    map = _project_field("map")
    links = _project_field("links")
    references = _project_field("references")
    text_links = _project_field("text_links")
    _clipboard_project = _project_field("_clipboard_project")
    _completed = _project_field("_completed")
    _measure_progress = _project_field("_measure_progress")
    reminders = _project_field("reminders")
    deadlines = _project_field("deadlines")
    _bookmarks = _project_field("_bookmarks")
    _kanban = _project_field("_kanban")
    plan_schedules = _project_field("plan_schedules")
    plan_ranges = _project_field("plan_ranges")
    causal_diagrams = _project_field("causal_diagrams")
    _undo = _project_field("_undo")
    _redo = _project_field("_redo")
    _creating_tab = _project_field("_creating_tab")
    _changing_tabs = _project_field("_changing_tabs")
    exchange_tabs = _project_field("exchange_tabs")

    def __init__(self, project, window):
        QObject.__init__(self, window)
        self._project = project
        self._tabs = project._tabs
        self._init_view()
        self._scope_tab = project._scope_tab
        self._date_filter = project._date_filter
        self._activity_filter = project._activity_filter
        self._priority_filter = project._priority_filter
        self._restore_selection(project._selection_state())
        self._syncing = False
        project.loading.connect(self.loading)
        project.loading.connect(self.invalidated)
        project.clipboardChanged.connect(self.clipboardChanged)
        project.sceneChanged.connect(self._receive_scene)
        self.sceneChanged.connect(self._publish_scene)
        project.planChanged.connect(self.planChanged)
        self.historyRestored.connect(project.historyRestored)
        self.errorOccurred.connect(project.errorOccurred)
        self.tabActivated.connect(project.tabActivated)
        self.parentContextRequested.connect(project.parentContextRequested)

    def _notify_plan(self):
        self._project.planChanged.emit()

    def _receive_scene(self):
        if self._syncing:
            return
        if ((self._scope_tab and self._scope_tab not in self.links.values())
                or (self._activity_filter and self._activity_node() is None)):
            self.invalidated.emit()
            return
        self._refresh(self)

    def _publish_scene(self):
        if not self._syncing:
            self._refresh(self._project)

    def _refresh(self, target):
        # A synchronous relay lets other windows update without echoing the
        # change back to its origin or sharing selection/search notifications.
        self._syncing = True
        try:
            target._validate_view_selection()
            target.sceneChanged.emit()
            target.changed.emit()
        finally:
            self._syncing = False
