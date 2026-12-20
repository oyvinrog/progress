"""Shared task model for use across actiondraw and other modules.

This module provides the Task dataclass and TaskModel class that were
previously embedded in progress_list.py, making them available for
independent use by actiondraw.
"""

from actiondraw.recurrence import repeat_rule, load_repeat, repeat_text, next_occurrence, occurrence_window

import copy
import hashlib
import uuid
import json
import math
import os
import random
import subprocess
import sys
import threading
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import (
    QAbstractListModel,
    QCoreApplication,
    QModelIndex,
    QObject,
    Qt,
    QTimer,
    QUrl,
    QSettings,
    Signal,
    Slot,
    Property,
)
from PySide6.QtGui import QColor
from progress_crypto import (
    CryptoError,
    DerivedKeyMaterial,
    EncryptionCredentials,
    decrypt_and_derive_key_material,
    decrypt_project_data,
    derive_key_material,
    encrypt_project_data,
    encrypt_with_derived_key,
    has_yubikey_cli,
    is_encrypted_envelope,
    yubikey_support_guidance,
)
from actiondraw.markdown_tab_clipboard import parse_tabs_from_clipboard_text
from actiondraw.priorityplot.day import DayPriorities
from actiondraw.priorityplot.model import (
    clamp_subjective_value,
    clamp_time_hours,
    compute_priority_score,
    normalize_priority_weight,
)
from actiondraw.mindmap import MindMapController
from actiondraw.markdown_note_tabs import normalize_editor_tabs


CRACK_MODEL_PROFILE_NAME = "Top-end GPU cluster"
CRACK_MODEL_ARGON2_GUESSES_PER_SECOND = 300_000_000.0
CRACK_MODEL_UNIVERSE_AGE_SECONDS = 13.8e9 * 365.25 * 24 * 60 * 60
CRACK_MODEL_COMMON_WORDS = (
    "password",
    "passphrase",
    "secret",
    "welcome",
    "qwerty",
    "letmein",
    "admin",
    "iloveyou",
    "dragon",
    "progress",
)
CRACK_MODEL_KDF_PARAMS_TEXT = "Argon2id t=3, m=65536, p=1"
DEFAULT_NTFY_SERVER = "https://ntfy.sh"


def _coalesce_ntfy_settings(
    server: Optional[str] = None,
    topic: Optional[str] = None,
    token: Optional[str] = None,
) -> Tuple[str, str, str]:
    """Resolve ntfy settings from explicit values with environment fallback."""
    resolved_server = (server if server is not None else os.getenv("PROGRESS_NTFY_SERVER", DEFAULT_NTFY_SERVER)).strip()
    resolved_topic = (topic if topic is not None else os.getenv("PROGRESS_NTFY_TOPIC", "")).strip()
    resolved_token = (token if token is not None else os.getenv("PROGRESS_NTFY_TOKEN", "")).strip()
    if not resolved_server:
        resolved_server = DEFAULT_NTFY_SERVER
    return resolved_server, resolved_topic, resolved_token


def _send_ntfy_message(server: str, topic: str, title: str, message: str, token: str = "") -> None:
    """Send a single ntfy message using the HTTP publish API."""
    normalized_server = (server or DEFAULT_NTFY_SERVER).strip().rstrip("/")
    normalized_topic = (topic or "").strip().strip("/")
    if not normalized_topic:
        return

    url = f"{normalized_server}/{urllib.parse.quote(normalized_topic, safe='')}"
    data = message.encode("utf-8")
    headers = {
        "Title": title,
        "Tags": "alarm_clock",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=10):
        pass


def _publish_ntfy_message_async(
    title: str,
    message: str,
    server: Optional[str] = None,
    topic: Optional[str] = None,
    token: Optional[str] = None,
    callback: Optional[Callable[[bool, str], None]] = None,
) -> None:
    """Publish an ntfy message in a background thread when configured."""
    resolved_server, resolved_topic, resolved_token = _coalesce_ntfy_settings(server, topic, token)
    if not resolved_topic:
        if callback is not None:
            callback(False, "Notifications are not configured until you set an ntfy topic")
        return

    def _worker() -> None:
        try:
            _send_ntfy_message(resolved_server, resolved_topic, title, message, resolved_token)
            if callback is not None:
                callback(True, "")
        except (OSError, urllib.error.URLError, ValueError) as exc:
            print(f"Failed to publish ntfy reminder: {exc}", file=sys.stderr)
            if callback is not None:
                callback(False, str(exc))

    threading.Thread(target=_worker, name="ntfy-reminder", daemon=True).start()


def _parse_local_datetime(reminder_str: str) -> Optional[float]:
    """Parse a local or ISO datetime string into a timestamp."""
    normalized = str(reminder_str or "").strip()
    if not normalized:
        return None

    for fmt in (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%dT%H:%M:%S",
    ):
        try:
            parsed = datetime.strptime(normalized, fmt)
            return parsed.timestamp()
        except ValueError:
            continue

    try:
        parsed = datetime.fromisoformat(normalized)
        return parsed.timestamp()
    except ValueError:
        return None


def _format_short_countdown(total_seconds: float) -> str:
    """Format remaining seconds as M:SS or H:MM:SS for reminder countdowns."""
    total_secs = max(0, int(math.floor(float(total_seconds))))
    hours, remainder = divmod(total_secs, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _infer_charset_size(passphrase: str) -> int:
    """Infer the brute-force character pool from observed passphrase characters."""
    has_lower = any("a" <= ch <= "z" for ch in passphrase)
    has_upper = any("A" <= ch <= "Z" for ch in passphrase)
    has_digit = any(ch.isdigit() for ch in passphrase)
    has_space = any(ch.isspace() for ch in passphrase)
    has_symbol = any((not ch.isalnum()) and (not ch.isspace()) and ord(ch) <= 127 for ch in passphrase)
    has_non_ascii = any(ord(ch) > 127 for ch in passphrase)

    charset = 0
    if has_lower:
        charset += 26
    if has_upper:
        charset += 26
    if has_digit:
        charset += 10
    if has_symbol:
        charset += 33
    if has_space:
        charset += 1
    if has_non_ascii:
        # Use a broad bucket for non-ASCII scripts/symbols.
        charset += 2048
    return max(charset, 1)


def _estimate_bruteforce_guesses(passphrase: str) -> int:
    """Estimate brute-force search space C^L."""
    if not passphrase:
        return 0
    charset = _infer_charset_size(passphrase)
    return charset ** len(passphrase)


def _detect_diceware(passphrase: str) -> Tuple[bool, int, int]:
    """Detect if passphrase looks like diceware (wordlist-based).

    Checks common separators (hyphen, space, dot, underscore) and whether
    every token is a plausible dictionary word (all-alpha, 3-9 chars).

    Returns (is_diceware, num_words, wordlist_size).
    """
    for sep in ("-", " ", ".", "_"):
        if sep not in passphrase:
            continue
        tokens = passphrase.split(sep)
        if len(tokens) < 3:
            continue
        if all(t.isalpha() and 3 <= len(t) <= 9 for t in tokens):
            # Assume EFF large wordlist (7776) as the most common source.
            # Even if the user typed this by hand, an attacker would try
            # a wordlist attack first, so this is the honest estimate.
            return True, len(tokens), 7776
    return False, 0, 0


def _has_sequence_run(text: str) -> bool:
    if len(text) < 3:
        return False
    for i in range(len(text) - 2):
        a = ord(text[i])
        b = ord(text[i + 1])
        c = ord(text[i + 2])
        if (b - a == 1 and c - b == 1) or (b - a == -1 and c - b == -1):
            return True
    return False


def _estimate_human_effective_bits(passphrase: str) -> float:
    """Estimate effective entropy bits for user-chosen passphrases."""
    if not passphrase:
        return 0.0

    charset = _infer_charset_size(passphrase)
    base_bits = len(passphrase) * math.log2(charset)

    lower = passphrase.lower()
    penalties = 0.0

    if lower in CRACK_MODEL_COMMON_WORDS:
        penalties += 26.0

    for token in CRACK_MODEL_COMMON_WORDS:
        if token in lower:
            penalties += 8.0
            break

    if len(set(passphrase)) <= max(1, len(passphrase) // 4):
        penalties += 8.0

    if _has_sequence_run(lower):
        penalties += 6.0

    if len(passphrase) < 12:
        penalties += float(12 - len(passphrase)) * 1.5

    if passphrase.isdigit():
        penalties += 10.0
    elif passphrase.isalpha():
        penalties += 7.0

    year_like = any(str(year) in lower for year in range(1950, 2101))
    if year_like:
        penalties += 5.0

    effective_bits = max(4.0, min(base_bits, base_bits - penalties))
    return effective_bits


def _estimate_human_guesses(passphrase: str) -> float:
    """Convert effective entropy bits into an equivalent search-space size."""
    bits = _estimate_human_effective_bits(passphrase)
    if bits <= 0:
        return 0.0
    return 2.0 ** bits


def _estimate_crack_seconds(guesses: float, guesses_per_second: float) -> Tuple[float, float]:
    """Return (expected_seconds, worst_case_seconds)."""
    if guesses <= 0 or guesses_per_second <= 0:
        return (0.0, 0.0)
    worst = guesses / guesses_per_second
    return (worst / 2.0, worst)


def _format_duration_human(seconds: float) -> str:
    if not math.isfinite(seconds):
        return "not available"
    if seconds <= 1.0:
        return "less than a second"
    if seconds >= CRACK_MODEL_UNIVERSE_AGE_SECONDS:
        return "longer than the age of the universe"

    hour = 3600.0
    day = 24.0 * hour
    year = 365.25 * day

    def _fmt(value: float, digits: int = 1) -> str:
        if value >= 1000:
            return f"{value:,.0f}"
        rounded = round(value, digits)
        if float(rounded).is_integer():
            return str(int(rounded))
        return f"{rounded}"

    if seconds < 48 * hour:
        primary_value = seconds / hour
        primary = f"{_fmt(primary_value)} hours"
    elif seconds < 730 * day:
        primary_value = seconds / day
        primary = f"{_fmt(primary_value)} days"
    else:
        primary_value = seconds / year
        primary = f"{_fmt(primary_value)} years"

    days_value = seconds / day
    hours_value = seconds / hour
    years_value = seconds / year
    return (
        f"{primary} (~{_fmt(days_value)} days, "
        f"~{_fmt(hours_value)} hours, "
        f"~{_fmt(years_value, 2)} years)"
    )


def _build_passphrase_crack_time_report(passphrase: str, *, include_yubikey_note: bool = False) -> str:
    """Build a human-readable dual estimate from the current passphrase."""
    if not passphrase:
        return "Enter a passphrase to see a crack-time estimate."

    brute_guesses = float(_estimate_bruteforce_guesses(passphrase))
    human_guesses = _estimate_human_guesses(passphrase)
    brute_expected, brute_worst = _estimate_crack_seconds(
        brute_guesses,
        CRACK_MODEL_ARGON2_GUESSES_PER_SECOND,
    )
    human_expected, human_worst = _estimate_crack_seconds(
        human_guesses,
        CRACK_MODEL_ARGON2_GUESSES_PER_SECOND,
    )

    is_diceware, num_words, wordlist_size = _detect_diceware(passphrase)

    lines = [
        f"Model: {CRACK_MODEL_PROFILE_NAME}, {CRACK_MODEL_KDF_PARAMS_TEXT}.",
        "Assumes offline attack against Argon2id-derived key material.",
    ]

    if is_diceware:
        diceware_guesses = float(wordlist_size ** num_words)
        diceware_bits = num_words * math.log2(wordlist_size)
        dw_expected, dw_worst = _estimate_crack_seconds(
            diceware_guesses,
            CRACK_MODEL_ARGON2_GUESSES_PER_SECOND,
        )
        lines.append(
            f"Wordlist attack ({num_words} words from {wordlist_size:,}-word list, "
            f"~{diceware_bits:.1f} bits): "
            f"Expected {_format_duration_human(dw_expected)}; "
            f"Worst-case {_format_duration_human(dw_worst)}."
        )
    else:
        lines.append(
            "Brute-force (charset^length): "
            f"Expected {_format_duration_human(brute_expected)}; "
            f"Worst-case {_format_duration_human(brute_worst)}."
        )
        lines.append(
            "Human-pattern adjusted: "
            f"Expected {_format_duration_human(human_expected)}; "
            f"Worst-case {_format_duration_human(human_worst)}."
        )

    if include_yubikey_note:
        lines.append("Note: Passphrase+YubiKey mode also requires YubiKey-derived secret material.")
    return "\n".join(lines)


def _validate_passphrase_confirmation(passphrase: str, confirmation: str) -> Tuple[bool, str]:
    """Validate passphrase + confirmation fields for save operations."""
    if not passphrase:
        return False, "Passphrase cannot be empty."
    if not confirmation:
        return False, "Confirm your passphrase."
    if passphrase != confirmation:
        return False, "Passphrases do not match."
    return True, "Passphrases match."


@dataclass
class Task:
    """Represents a single task with time tracking."""
    title: str
    completed: bool = False
    time_spent: float = 0.0  # minutes
    start_time: Optional[float] = None  # timestamp when started
    parent_index: int = -1  # -1 for root tasks, else index of parent
    indent_level: int = 0
    custom_estimate: Optional[float] = None  # minutes, overrides avg estimate if set
    countdown_duration: Optional[float] = None  # countdown duration in seconds
    countdown_start: Optional[float] = None  # timestamp when countdown started
    reminder_at: Optional[float] = None  # local timestamp when reminder should fire
    reminder_send_notification: bool = False  # whether to publish to ntfy when due
    reminder_repeat: Optional[dict] = None
    contract_deadline_at: Optional[float] = None  # local timestamp when contract deadline is due
    contract_punishment: str = ""  # user-defined punishment text
    contract_breached: bool = False  # whether deadline has passed before completion
    contract_breach_notified: bool = False  # whether breach alert has been emitted


@dataclass
class StandaloneReminder:
    """Represents a project-wide reminder that is not tied to a task."""

    title: str
    reminder_at: float
    reminder_send_notification: bool = False
    reminder_repeat: Optional[dict] = None


@dataclass
class Tab:
    """Represents a single tab containing tasks and diagram data."""
    name: str
    tasks: Dict[str, Any]  # TaskModel.to_dict() data
    diagram: Dict[str, Any]  # DiagramModel.to_dict() data
    markdown_tabs: List[Dict[str, str]] = field(default_factory=list)
    priority: int = 0  # 0 = no priority, 1-3 = priority levels
    priority_time_hours: float = 1.01
    priority_subjective_value: float = 1.0
    priority_score: float = 0.0
    include_in_priority_plot: bool = True
    icon: str = ""
    color: str = ""
    pinned: bool = False
    goals: List[Dict[str, Any]] = field(default_factory=list)
    assessment: Dict[str, Any] = field(default_factory=lambda: {
        "problemUnderstanding": 1,
        "outcomeUnderstanding": 1,
        "ambitionRaised": False,
    })
    goal_start_date: Optional[str] = None
    goal_end_date: Optional[str] = None
    kanban_status: str = "todo"
    kanban_duration_hours: int = 1
    kanban_slot_hour: int = -1
    kanban_added_at: Optional[float] = field(default_factory=time.time)
    action_paint: Dict[str, Any] = field(default_factory=lambda: {
        "elements": [], "actions": [], "last_imported_signature": ""
    })

    # Read-only legacy input; ProjectManager migrates this onto the mind-map root.
    causal_model: Dict[str, Any] = field(default_factory=lambda: {
        "version": 2, "nodes": [], "edges": [], "description": "",
        "action_order": [], "last_imported_signature": "",
        "imported_action_ids": {"actiondraw": [], "mindmap": []}
    })

    id: str = field(default_factory=lambda: str(uuid.uuid4()))


@dataclass
class NavigationSnapshot:
    """Represents a restorable drill-navigation context."""
    tab_index: int
    task_index: int = -1
    view_kind: str = "diagram"
    date_filter: str = ""
    activity_filter: str = ""
    selected_node: str = ""


class TaskModel(QAbstractListModel):
    """Qt model for managing a list of tasks with time estimation."""
    
    TitleRole = Qt.UserRole + 1
    CompletedRole = Qt.UserRole + 2
    TimeSpentRole = Qt.UserRole + 3
    EstimatedTimeRole = Qt.UserRole + 4
    CompletionTimeRole = Qt.UserRole + 5
    EstimatedTimeOfDayRole = Qt.UserRole + 6
    IndentLevelRole = Qt.UserRole + 7
    TotalEstimatedRole = Qt.UserRole + 8
    CountdownRemainingRole = Qt.UserRole + 9
    CountdownProgressRole = Qt.UserRole + 10
    CountdownExpiredRole = Qt.UserRole + 11
    CountdownActiveRole = Qt.UserRole + 12
    ReminderActiveRole = Qt.UserRole + 13
    ReminderAtRole = Qt.UserRole + 14
    ContractActiveRole = Qt.UserRole + 15
    ContractDeadlineRole = Qt.UserRole + 16
    ContractRemainingRole = Qt.UserRole + 17
    ContractBreachedRole = Qt.UserRole + 18
    ContractPunishmentRole = Qt.UserRole + 19

    avgTimeChanged = Signal()
    totalEstimateChanged = Signal()
    taskCountChanged = Signal()
    taskRenamed = Signal(int, str, arguments=['taskIndex', 'newTitle'])
    taskCompletionChanged = Signal(int, bool, arguments=['taskIndex', 'completed'])
    taskCountdownChanged = Signal(int, arguments=['taskIndex'])
    taskReminderChanged = Signal(int, arguments=['taskIndex'])
    taskReminderDue = Signal(int, str, bool, arguments=['taskIndex', 'taskTitle', 'sendNotification'])
    taskReminderTriggered = Signal(int, str, bool, float)
    taskContractChanged = Signal(int, arguments=['taskIndex'])
    taskContractTick = Signal(int, arguments=['taskIndex'])
    taskContractBreached = Signal(
        int,
        str,
        str,
        str,
        arguments=['taskIndex', 'taskTitle', 'punishment', 'deadlineText'],
    )

    def __init__(self, tasks: Optional[List[Task]] = None):
        super().__init__()
        self._tasks: List[Task] = tasks or []
        self._loading = False  # Flag to suppress signals during bulk loading
        self._timer = QTimer()
        self._timer.timeout.connect(self._updateActiveTasks)
        self._timer.start(1000)  # Update every second
        self.taskCountChanged.emit()

    def rowCount(self, parent: Optional[QModelIndex] = QModelIndex()) -> int:  # type: ignore[override]
        return len(self._tasks)

    @Property(int, notify=taskCountChanged)
    def taskCount(self) -> int:
        """Expose the current number of tasks to QML."""
        return len(self._tasks)

    @Slot(int, result=str)
    def getTaskTitle(self, index: int) -> str:
        """Get the title of a task by index."""
        if 0 <= index < len(self._tasks):
            return self._tasks[index].title
        return ""

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # type: ignore[override]
        if not index.isValid() or not (0 <= index.row() < len(self._tasks)):
            return None

        task = self._tasks[index.row()]
        if role == self.TitleRole:
            return task.title
        elif role == self.CompletedRole:
            return task.completed
        elif role == self.TimeSpentRole:
            return task.time_spent
        elif role == self.EstimatedTimeRole:
            return self._estimateTaskTime(index.row())
        elif role == self.CompletionTimeRole:
            return self._estimateCompletionTime(index.row())
        elif role == self.EstimatedTimeOfDayRole:
            return self._estimateTimeOfDay(index.row())
        elif role == self.IndentLevelRole:
            return task.indent_level
        elif role == self.CountdownRemainingRole:
            return self._getCountdownRemaining(task)
        elif role == self.CountdownProgressRole:
            return self._getCountdownProgress(task)
        elif role == self.CountdownExpiredRole:
            return self._isCountdownExpired(task)
        elif role == self.CountdownActiveRole:
            return self._isCountdownActive(task)
        elif role == self.ReminderActiveRole:
            return self._isReminderActive(task)
        elif role == self.ReminderAtRole:
            return self._formatReminderAt(task)
        elif role == self.ContractActiveRole:
            return self._isContractActive(task)
        elif role == self.ContractDeadlineRole:
            return self._formatContractDeadline(task)
        elif role == self.ContractRemainingRole:
            return self._getContractRemaining(task)
        elif role == self.ContractBreachedRole:
            return self._isContractBreached(task)
        elif role == self.ContractPunishmentRole:
            return self._getContractPunishment(task)
        return None

    def roleNames(self):  # type: ignore[override]
        return {
            self.TitleRole: b"title",
            self.CompletedRole: b"completed",
            self.TimeSpentRole: b"timeSpent",
            self.EstimatedTimeRole: b"estimatedTime",
            self.CompletionTimeRole: b"completionTime",
            self.EstimatedTimeOfDayRole: b"estimatedTimeOfDay",
            self.IndentLevelRole: b"indentLevel",
            self.TotalEstimatedRole: b"totalEstimated",
            self.CountdownRemainingRole: b"countdownRemaining",
            self.CountdownProgressRole: b"countdownProgress",
            self.CountdownExpiredRole: b"countdownExpired",
            self.CountdownActiveRole: b"countdownActive",
            self.ReminderActiveRole: b"reminderActive",
            self.ReminderAtRole: b"reminderAt",
            self.ContractActiveRole: b"contractActive",
            self.ContractDeadlineRole: b"contractDeadline",
            self.ContractRemainingRole: b"contractRemaining",
            self.ContractBreachedRole: b"contractBreached",
            self.ContractPunishmentRole: b"contractPunishment",
        }

    def _getAverageTaskTime(self) -> float:
        """Calculate average time per completed task."""
        completed_tasks = [t for t in self._tasks if t.completed and t.time_spent > 0]
        if not completed_tasks:
            return 0.0
        return sum(t.time_spent for t in completed_tasks) / len(completed_tasks)

    @Property(float, notify=avgTimeChanged)
    def averageTaskTime(self) -> float:
        return self._getAverageTaskTime()

    def _getTotalEstimatedTime(self) -> float:
        """Calculate total estimated time to complete all remaining tasks."""
        total = 0.0
        for i, task in enumerate(self._tasks):
            if not task.completed:
                total += self._estimateTaskTime(i)
        return total

    @Property(float, notify=totalEstimateChanged)
    def totalEstimatedTime(self) -> float:
        return self._getTotalEstimatedTime()

    @Property(float, notify=totalEstimateChanged)
    def percentageComplete(self) -> float:
        """Calculate percentage of tasks completed."""
        if not self._tasks:
            return 0.0
        completed = sum(1 for t in self._tasks if t.completed)
        return (completed / len(self._tasks)) * 100.0

    @Property(str, notify=totalEstimateChanged)
    def currentActiveTaskTitle(self) -> str:
        """Get the title of the first incomplete task (currently being worked on)."""
        for task in self._tasks:
            if not task.completed:
                return task.title
        return ""

    @Property(str, notify=totalEstimateChanged)
    def estimatedCompletionTimeOfDay(self) -> str:
        """Calculate the time of day when all tasks will be completed."""
        total_time = self._getTotalEstimatedTime()
        if total_time == 0:
            return ""

        future_time = datetime.now() + timedelta(minutes=total_time)
        return future_time.strftime("%H:%M")

    def _estimateTaskTime(self, row: int) -> float:
        """Estimate time for a single task to complete."""
        task = self._tasks[row]
        if task.completed:
            return task.time_spent

        # Use custom estimate if set
        if task.custom_estimate is not None:
            return task.custom_estimate

        avg_time = self._getAverageTaskTime()
        if avg_time == 0:
            return 0.0

        # Each task is estimated to take the average time
        return avg_time

    def _estimateCompletionTime(self, row: int) -> float:
        """Estimate when this task will be completed (cumulative time from now)."""
        task = self._tasks[row]
        if task.completed:
            return 0.0  # Already completed

        # Find the first incomplete task (currently being worked on)
        first_incomplete_idx = None
        for i, t in enumerate(self._tasks):
            if not t.completed:
                first_incomplete_idx = i
                break

        if first_incomplete_idx is None:
            return 0.0

        # Calculate cumulative time for all incomplete tasks before this one
        cumulative_time = 0.0

        for i in range(first_incomplete_idx, row + 1):
            if self._tasks[i].completed:
                continue

            task_estimate = self._estimateTaskTime(i)
            if task_estimate == 0:
                # No estimate available, skip
                continue

            if i == first_incomplete_idx:
                # First incomplete task: use remaining time
                remaining = task_estimate - self._tasks[i].time_spent
                cumulative_time += max(0.0, remaining)
            elif i < row:
                # Tasks before this one: use full estimate
                cumulative_time += task_estimate
            else:
                # This is the target task: add full estimate
                cumulative_time += task_estimate

        return cumulative_time

    def _estimateTimeOfDay(self, row: int) -> str:
        """Estimate the time of day when this task will be completed."""
        task = self._tasks[row]
        if task.completed:
            return ""  # Already completed, no estimate needed

        completion_time_minutes = self._estimateCompletionTime(row)
        if completion_time_minutes == 0:
            return ""

        # Calculate future time
        future_time = datetime.now() + timedelta(minutes=completion_time_minutes)
        return future_time.strftime("%H:%M")

    def _getCountdownRemaining(self, task: Task) -> float:
        """Get seconds remaining on countdown timer, or -1 if no timer."""
        if task.countdown_duration is None or task.countdown_start is None:
            return -1.0
        elapsed = time.time() - task.countdown_start
        remaining = task.countdown_duration - elapsed
        return max(0.0, remaining)

    def _getCountdownProgress(self, task: Task) -> float:
        """Get countdown progress as 0.0-1.0, or -1 if no timer."""
        if task.countdown_duration is None or task.countdown_start is None:
            return -1.0
        if task.countdown_duration <= 0:
            return 0.0
        elapsed = time.time() - task.countdown_start
        progress = 1.0 - (elapsed / task.countdown_duration)
        return max(0.0, min(1.0, progress))

    def _isCountdownExpired(self, task: Task) -> bool:
        """Return True if countdown has expired without task completion."""
        if task.completed:
            return False
        if task.countdown_duration is None or task.countdown_start is None:
            return False
        elapsed = time.time() - task.countdown_start
        return elapsed >= task.countdown_duration

    def _isCountdownActive(self, task: Task) -> bool:
        """Return True if countdown timer is active."""
        return task.countdown_duration is not None and task.countdown_start is not None

    def _isReminderActive(self, task: Task) -> bool:
        """Return True when the task has an active reminder."""
        return not task.completed and task.reminder_at is not None

    def _formatReminderAt(self, task: Task) -> str:
        """Return a human-readable local datetime for the reminder."""
        if task.completed or task.reminder_at is None:
            return ""
        return datetime.fromtimestamp(task.reminder_at).strftime("%Y-%m-%d %H:%M")

    def _getReminderNotificationEnabled(self, task: Task) -> bool:
        """Return whether the reminder should send an ntfy notification when due."""
        return bool(task.reminder_send_notification)

    def _isContractActive(self, task: Task) -> bool:
        """Return True when a task has an active contract."""
        return (
            not task.completed
            and task.contract_deadline_at is not None
            and bool(task.contract_punishment.strip())
        )

    def _formatContractDeadline(self, task: Task) -> str:
        """Return contract deadline as local datetime string."""
        if not self._isContractActive(task):
            return ""
        return datetime.fromtimestamp(task.contract_deadline_at).strftime("%Y-%m-%d %H:%M")

    def _getContractRemaining(self, task: Task) -> float:
        """Return seconds until deadline, or -1 if no active contract."""
        if not self._isContractActive(task):
            return -1.0
        return float(task.contract_deadline_at - time.time())

    def _isContractBreached(self, task: Task) -> bool:
        """Return True if task contract is breached."""
        if not self._isContractActive(task):
            return False
        return bool(task.contract_breached)

    def _getContractPunishment(self, task: Task) -> str:
        """Return punishment text for an active contract."""
        if not self._isContractActive(task):
            return ""
        return str(task.contract_punishment)

    def _parseReminderDateTime(self, reminder_str: str) -> Optional[float]:
        """Parse reminder datetime string as local time and return timestamp."""
        return _parse_local_datetime(reminder_str)

    @Slot(int, str)
    def setCountdownTimer(self, row: int, duration_str: str) -> None:
        """Set a countdown timer for a task.

        Args:
            row: Task index
            duration_str: Duration string like "30s", "2m", "1h", or just a number (seconds)
        """
        if row < 0 or row >= len(self._tasks):
            return

        duration_str = duration_str.strip().lower()
        if not duration_str:
            return

        try:
            # Parse duration string
            if duration_str.endswith('h'):
                hours = float(duration_str[:-1])
                seconds = hours * 3600
            elif duration_str.endswith('m'):
                minutes = float(duration_str[:-1])
                seconds = minutes * 60
            elif duration_str.endswith('s'):
                seconds = float(duration_str[:-1])
            else:
                # Default to seconds
                seconds = float(duration_str)

            if seconds <= 0:
                return

            task = self._tasks[row]
            task.countdown_duration = seconds
            task.countdown_start = time.time()

            idx = self.index(row, 0)
            self.dataChanged.emit(idx, idx, [
                self.CountdownRemainingRole,
                self.CountdownProgressRole,
                self.CountdownExpiredRole,
                self.CountdownActiveRole
            ])
            self.taskCountdownChanged.emit(row)

        except ValueError:
            # Invalid format, ignore
            return

    @Slot(int, str, result=bool)
    @Slot(int, str, bool, result=bool)
    @Slot(int, str, bool, "QVariantMap", result=bool)
    def setReminderAt(self, row: int, reminder_at_str: str, send_notification: bool = False, repeat=None) -> bool:
        """Set a local date/time reminder for a task.

        Accepted formats include:
        - YYYY-MM-DD HH:MM
        - YYYY-MM-DD HH:MM:SS
        - YYYY-MM-DDTHH:MM
        - YYYY-MM-DDTHH:MM:SS
        """
        if row < 0 or row >= len(self._tasks):
            return False

        reminder_at = self._parseReminderDateTime(reminder_at_str)
        if reminder_at is None:
            return False
        try:
            rule = repeat_rule(repeat, reminder_at)
        except (ValueError, TypeError):
            return False

        task = self._tasks[row]
        task.reminder_repeat = rule
        task.reminder_at = reminder_at
        task.reminder_send_notification = bool(send_notification)

        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [self.ReminderActiveRole, self.ReminderAtRole])
        self.taskReminderChanged.emit(row)
        return True

    @Slot(int, str, str, result=bool)
    def setContractAt(self, row: int, contract_deadline_str: str, punishment: str) -> bool:
        """Set a task contract with absolute local deadline and punishment."""
        if row < 0 or row >= len(self._tasks):
            return False

        punishment_text = punishment.strip()
        if not punishment_text:
            return False

        contract_deadline_at = self._parseReminderDateTime(contract_deadline_str)
        if contract_deadline_at is None:
            return False
        if contract_deadline_at <= time.time():
            return False

        task = self._tasks[row]
        task.contract_deadline_at = contract_deadline_at
        task.contract_punishment = punishment_text
        task.contract_breached = False
        task.contract_breach_notified = False

        idx = self.index(row, 0)
        self.dataChanged.emit(
            idx,
            idx,
            [
                self.ContractActiveRole,
                self.ContractDeadlineRole,
                self.ContractRemainingRole,
                self.ContractBreachedRole,
                self.ContractPunishmentRole,
            ],
        )
        self.taskContractChanged.emit(row)
        return True

    @Slot(int)
    def clearReminderAt(self, row: int) -> None:
        """Clear a task reminder."""
        if row < 0 or row >= len(self._tasks):
            return

        task = self._tasks[row]
        if task.reminder_at is None and not task.reminder_send_notification:
            return
        task.reminder_at = None
        task.reminder_repeat = None
        task.reminder_send_notification = False

        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [self.ReminderActiveRole, self.ReminderAtRole])
        self.taskReminderChanged.emit(row)

    def isReminderNotificationEnabled(self, row: int) -> bool:
        """Return whether the given task reminder should publish to ntfy."""
        if row < 0 or row >= len(self._tasks):
            return False
        return self._getReminderNotificationEnabled(self._tasks[row])

    @Slot(int)
    def clearContract(self, row: int) -> None:
        """Clear a task contract."""
        if row < 0 or row >= len(self._tasks):
            return

        task = self._tasks[row]
        had_contract = self._isContractActive(task) or task.contract_deadline_at is not None
        if not had_contract:
            return

        task.contract_deadline_at = None
        task.contract_punishment = ""
        task.contract_breached = False
        task.contract_breach_notified = False

        idx = self.index(row, 0)
        self.dataChanged.emit(
            idx,
            idx,
            [
                self.ContractActiveRole,
                self.ContractDeadlineRole,
                self.ContractRemainingRole,
                self.ContractBreachedRole,
                self.ContractPunishmentRole,
            ],
        )
        self.taskContractChanged.emit(row)

    @Slot(int)
    def clearCountdownTimer(self, row: int) -> None:
        """Clear the countdown timer for a task.

        Args:
            row: Task index
        """
        if row < 0 or row >= len(self._tasks):
            return

        task = self._tasks[row]
        task.countdown_duration = None
        task.countdown_start = None

        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [
            self.CountdownRemainingRole,
            self.CountdownProgressRole,
            self.CountdownExpiredRole,
            self.CountdownActiveRole
        ])
        self.taskCountdownChanged.emit(row)

    @Slot(int)
    def restartCountdownTimer(self, row: int) -> None:
        """Restart the countdown timer for a task to its full duration.

        Args:
            row: Task index
        """
        if row < 0 or row >= len(self._tasks):
            return

        task = self._tasks[row]
        if task.countdown_duration is None:
            return

        task.countdown_start = time.time()

        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [
            self.CountdownRemainingRole,
            self.CountdownProgressRole,
            self.CountdownExpiredRole,
            self.CountdownActiveRole
        ])
        self.taskCountdownChanged.emit(row)

    def _updateActiveTasks(self) -> None:
        """Update time spent on active (incomplete) tasks and countdown timers."""
        current_time = time.time()
        changed = False
        countdown_task_indices = []
        due_reminders: List[Tuple[int, str, bool, float]] = []
        contract_task_indices = []
        due_contracts: List[Tuple[int, str, str, str]] = []

        for i, task in enumerate(self._tasks):
            if not task.completed and task.start_time:
                elapsed = (current_time - task.start_time) / 60.0  # to minutes
                task.time_spent += elapsed
                task.start_time = current_time
                changed = True

            # Track tasks with active countdown timers
            if task.countdown_duration is not None and task.countdown_start is not None:
                countdown_task_indices.append(i)

            if task.reminder_at is not None and not task.completed and task.reminder_at <= current_time:
                due_reminders.append((i, task.title, bool(task.reminder_send_notification), task.reminder_at))

            if self._isContractActive(task):
                contract_task_indices.append(i)
                if task.contract_deadline_at <= current_time and not task.contract_breached:
                    task.contract_breached = True
                if task.contract_breached and not task.contract_breach_notified:
                    due_contracts.append(
                        (
                            i,
                            task.title,
                            task.contract_punishment,
                            datetime.fromtimestamp(task.contract_deadline_at).strftime("%Y-%m-%d %H:%M"),
                        )
                    )

        # Update all rows if any task changed, since completion times are interdependent
        if changed and len(self._tasks) > 0:
            first = self.index(0, 0)
            last = self.index(len(self._tasks) - 1, 0)
            self.dataChanged.emit(first, last, [self.TimeSpentRole, self.CompletionTimeRole, self.EstimatedTimeOfDayRole])

        # Update countdown timer displays and notify listeners (like DiagramModel)
        for i in countdown_task_indices:
            idx = self.index(i, 0)
            self.dataChanged.emit(idx, idx, [
                self.CountdownRemainingRole,
                self.CountdownProgressRole,
                self.CountdownExpiredRole
            ])
            # Emit signal so DiagramModel can update its own dataChanged
            self.taskCountdownChanged.emit(i)

        for i in contract_task_indices:
            idx = self.index(i, 0)
            self.dataChanged.emit(
                idx,
                idx,
                [
                    self.ContractActiveRole,
                    self.ContractDeadlineRole,
                    self.ContractRemainingRole,
                    self.ContractBreachedRole,
                    self.ContractPunishmentRole,
                ],
            )
            # Time passing is a display update, not a project mutation.
            self.taskContractTick.emit(i)

        for i, task_title, send_notification, reminder_at in due_reminders:
            task = self._tasks[i]
            task.reminder_at = next_occurrence(task.reminder_repeat, current_time) if task.reminder_repeat else None
            idx = self.index(i, 0)
            self.dataChanged.emit(idx, idx, [self.ReminderActiveRole, self.ReminderAtRole])
            self.taskReminderChanged.emit(i)
            self.taskReminderDue.emit(i, task_title, send_notification)
            if not task.reminder_repeat:
                task.reminder_send_notification = False
            self.taskReminderTriggered.emit(i, task_title, send_notification, reminder_at)

        for i, task_title, punishment, deadline_text in due_contracts:
            task = self._tasks[i]
            task.contract_breach_notified = True
            idx = self.index(i, 0)
            self.dataChanged.emit(idx, idx, [self.ContractBreachedRole])
            self.taskContractChanged.emit(i)
            self.taskContractBreached.emit(i, task_title, punishment, deadline_text)

    def addTask(self, title: str, parent_row: int = -1) -> None:
        """Add a new task to the model."""
        title = title.strip()
        if not title:
            return

        indent = 0
        if parent_row >= 0 and parent_row < len(self._tasks):
            indent = self._tasks[parent_row].indent_level + 1

        task = Task(
            title=title,
            start_time=time.time(),
            parent_index=parent_row,
            indent_level=indent,
        )

        insert_pos = len(self._tasks)
        if parent_row >= 0:
            # Insert after parent and its existing children
            insert_pos = parent_row + 1
            while insert_pos < len(self._tasks) and self._tasks[insert_pos].indent_level > indent - 1:
                insert_pos += 1

        self.beginInsertRows(QModelIndex(), insert_pos, insert_pos)
        self._tasks.insert(insert_pos, task)
        self.endInsertRows()
        self.totalEstimateChanged.emit()
        self.taskCountChanged.emit()

    def addTaskWithParent(self, title: str, parent_row: int = -1) -> int:
        """Add a new task and return its row index."""
        title = title.strip()
        if not title:
            return -1

        indent = 0
        if parent_row >= 0 and parent_row < len(self._tasks):
            indent = self._tasks[parent_row].indent_level + 1

        task = Task(
            title=title,
            start_time=time.time(),
            parent_index=parent_row,
            indent_level=indent,
        )

        insert_pos = len(self._tasks)
        if parent_row >= 0:
            insert_pos = parent_row + 1
            while insert_pos < len(self._tasks) and self._tasks[insert_pos].indent_level > indent - 1:
                insert_pos += 1

        self.beginInsertRows(QModelIndex(), insert_pos, insert_pos)
        self._tasks.insert(insert_pos, task)
        self.endInsertRows()
        self.totalEstimateChanged.emit()
        self.taskCountChanged.emit()
        return insert_pos

    def toggleComplete(self, row: int, completed: bool) -> None:
        """Toggle task completion status."""
        if row < 0 or row >= len(self._tasks):
            return

        task = self._tasks[row]
        had_active_reminder = task.reminder_at is not None
        had_active_contract = self._isContractActive(task)
        task.completed = completed

        if completed:
            # Finalize time
            if task.start_time:
                elapsed = (time.time() - task.start_time) / 60.0
                task.time_spent += elapsed
                task.start_time = None
            # Clear countdown timer when task is completed
            task.countdown_duration = None
            task.countdown_start = None
            task.reminder_at = None
            task.reminder_repeat = None
            task.contract_deadline_at = None
            task.contract_punishment = ""
            task.contract_breached = False
            task.contract_breach_notified = False
        else:
            # Restart timing
            task.start_time = time.time()

        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx)
        self.taskCompletionChanged.emit(row, completed)
        if completed and had_active_reminder:
            self.taskReminderChanged.emit(row)
        if completed and had_active_contract:
            self.taskContractChanged.emit(row)
        self.avgTimeChanged.emit()
        self.totalEstimateChanged.emit()

        # Update estimates for all tasks
        if len(self._tasks) > 0:
            first = self.index(0, 0)
            last = self.index(len(self._tasks) - 1, 0)
            self.dataChanged.emit(first, last, [self.EstimatedTimeRole, self.CompletionTimeRole, self.EstimatedTimeOfDayRole])

    def addSubtask(self, parent_row: int) -> None:
        """Add a subtask under the given parent task."""
        if parent_row < 0 or parent_row >= len(self._tasks):
            return

        # Create placeholder subtask
        self.addTask("Subtask", parent_row)

    def renameTask(self, row: int, new_title: str) -> None:
        """Rename an existing task."""
        if row < 0 or row >= len(self._tasks):
            return

        new_title = new_title.strip()
        if not new_title:
            return

        old_title = self._tasks[row].title
        if old_title == new_title:
            return

        self._tasks[row].title = new_title
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [self.TitleRole])
        self.taskRenamed.emit(row, new_title)

    def setCustomEstimate(self, row: int, estimate_str: str) -> None:
        """Set a custom time estimate for a task.

        Args:
            row: Task index
            estimate_str: Time string like "30m", "2h", "1.5h", or just a number (minutes)
        """
        if row < 0 or row >= len(self._tasks):
            return

        estimate_str = estimate_str.strip().lower()
        if not estimate_str:
            # Clear custom estimate
            self._tasks[row].custom_estimate = None
        else:
            try:
                # Parse time string
                if estimate_str.endswith('h'):
                    # Hours
                    hours = float(estimate_str[:-1])
                    minutes = hours * 60
                elif estimate_str.endswith('m'):
                    # Minutes
                    minutes = float(estimate_str[:-1])
                else:
                    # Default to minutes
                    minutes = float(estimate_str)

                self._tasks[row].custom_estimate = max(0.0, minutes)
            except ValueError:
                # Invalid format, ignore
                return

        # Update UI
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [self.EstimatedTimeRole, self.CompletionTimeRole, self.EstimatedTimeOfDayRole])

        # Update total estimate
        self.totalEstimateChanged.emit()

        # Update all completion times since they depend on estimates
        if len(self._tasks) > 0:
            first = self.index(0, 0)
            last = self.index(len(self._tasks) - 1, 0)
            self.dataChanged.emit(first, last, [self.CompletionTimeRole, self.EstimatedTimeOfDayRole])

    def moveTask(self, from_row: int, to_row: int) -> None:
        """Move a task from one position to another."""
        if (
            from_row == to_row
            or from_row < 0
            or to_row < 0
            or from_row >= len(self._tasks)
            or to_row >= len(self._tasks)
        ):
            return

        # Qt's beginMoveRows expects destination to be the position before removal
        destination = to_row + 1 if to_row > from_row else to_row
        self.beginMoveRows(QModelIndex(), from_row, from_row, QModelIndex(), destination)
        task = self._tasks.pop(from_row)
        self._tasks.insert(to_row, task)
        self.endMoveRows()

        # Update completion time estimates since order changed
        if len(self._tasks) > 0:
            first = self.index(0, 0)
            last = self.index(len(self._tasks) - 1, 0)
            self.dataChanged.emit(first, last, [self.CompletionTimeRole, self.EstimatedTimeOfDayRole])

    def removeAt(self, row: int) -> None:
        """Remove a task and all its children."""
        if row < 0 or row >= len(self._tasks):
            return

        # Remove task and all its children
        task = self._tasks[row]
        rows_to_remove = [row]

        # Find all children
        i = row + 1
        while i < len(self._tasks) and self._tasks[i].indent_level > task.indent_level:
            rows_to_remove.append(i)
            i += 1

        # Remove in reverse order to maintain indices
        for r in reversed(rows_to_remove):
            self.beginRemoveRows(QModelIndex(), r, r)
            self._tasks.pop(r)
            self.endRemoveRows()

        self.avgTimeChanged.emit()
        self.totalEstimateChanged.emit()
        self.taskCountChanged.emit()

    def _task_to_dict(
        self,
        task: Task,
        indent_level: Optional[int] = None,
        parent_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        task_dict = {
            "title": task.title,
            "completed": task.completed,
            "time_spent": task.time_spent,
            "parent_index": task.parent_index if parent_index is None else parent_index,
            "indent_level": task.indent_level if indent_level is None else indent_level,
            "custom_estimate": task.custom_estimate,
        }
        if task.countdown_duration is not None:
            task_dict["countdown_duration"] = task.countdown_duration
        if task.countdown_start is not None:
            task_dict["countdown_start"] = task.countdown_start
        if task.reminder_at is not None:
            task_dict["reminder_at"] = task.reminder_at
            if task.reminder_repeat:
                task_dict["reminder_repeat"] = task.reminder_repeat.copy()
            if task.reminder_send_notification:
                task_dict["reminder_send_notification"] = True
        if task.contract_deadline_at is not None:
            task_dict["contract_deadline_at"] = task.contract_deadline_at
            task_dict["contract_punishment"] = task.contract_punishment
            task_dict["contract_breached"] = task.contract_breached
            task_dict["contract_breach_notified"] = task.contract_breach_notified
        return task_dict

    def getSubtasksData(self, parent_row: int) -> Dict[str, Any]:
        """Return child tasks of a parent as a to_dict-style payload."""
        if parent_row < 0 or parent_row >= len(self._tasks):
            return {"tasks": []}

        parent_indent = self._tasks[parent_row].indent_level
        start = parent_row + 1
        if start >= len(self._tasks) or self._tasks[start].indent_level <= parent_indent:
            return {"tasks": []}

        tasks_data: List[Dict[str, Any]] = []
        base_indent = parent_indent + 1
        last_index_by_indent: List[int] = []

        for i in range(start, len(self._tasks)):
            child = self._tasks[i]
            if child.indent_level <= parent_indent:
                break

            normalized_indent = max(0, child.indent_level - base_indent)
            while len(last_index_by_indent) <= normalized_indent:
                last_index_by_indent.append(-1)

            parent_index = -1 if normalized_indent == 0 else last_index_by_indent[normalized_indent - 1]
            tasks_data.append(self._task_to_dict(child, normalized_indent, parent_index))

            last_index_by_indent[normalized_indent] = len(tasks_data) - 1
            if len(last_index_by_indent) > normalized_indent + 1:
                last_index_by_indent = last_index_by_indent[: normalized_indent + 1]

        return {"tasks": tasks_data}

    def clear(self) -> None:
        """Clear all tasks from the model."""
        if not self._tasks:
            return
        self.beginRemoveRows(QModelIndex(), 0, len(self._tasks) - 1)
        self._tasks.clear()
        self.endRemoveRows()
        self.avgTimeChanged.emit()
        self.totalEstimateChanged.emit()
        self.taskCountChanged.emit()

    def pasteSampleTasks(self) -> None:
        """Add sample tasks for testing."""
        sample_tasks = [
            "Review pull requests",
            "Write documentation",
            "Fix critical bug",
            "Update dependencies",
            "Code review meeting",
        ]
        for title in sample_tasks:
            self.addTask(title)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize tasks to a dictionary for saving.

        Returns:
            Dictionary containing all task data.
        """
        tasks_data = []
        for task in self._tasks:
            tasks_data.append(self._task_to_dict(task))
        return {"tasks": tasks_data}

    def from_dict(self, data: Dict[str, Any]) -> None:
        """Load tasks from a dictionary.

        Args:
            data: Dictionary containing task data (from to_dict).
        """
        self._loading = True
        try:
            # Clear existing tasks without emitting signals
            if self._tasks:
                self.beginRemoveRows(QModelIndex(), 0, len(self._tasks) - 1)
                self._tasks.clear()
                self.endRemoveRows()

            # Load new tasks with batch insertion
            tasks_data = data.get("tasks", [])
            if tasks_data:
                new_tasks = []
                for task_data in tasks_data:
                    task = Task(
                        title=task_data.get("title", ""),
                        completed=task_data.get("completed", False),
                        time_spent=task_data.get("time_spent", 0.0),
                        parent_index=task_data.get("parent_index", -1),
                        indent_level=task_data.get("indent_level", 0),
                        custom_estimate=task_data.get("custom_estimate"),
                        countdown_duration=task_data.get("countdown_duration"),
                        countdown_start=task_data.get("countdown_start"),
                        reminder_at=task_data.get("reminder_at"),
                        reminder_repeat=load_repeat(task_data.get("reminder_repeat"), task_data.get("reminder_at")),
                        reminder_send_notification=task_data.get("reminder_send_notification", False),
                        contract_deadline_at=task_data.get("contract_deadline_at"),
                        contract_punishment=task_data.get("contract_punishment", ""),
                        contract_breached=task_data.get("contract_breached", False),
                        contract_breach_notified=task_data.get("contract_breach_notified", False),
                    )
                    # Don't auto-start timing for loaded tasks
                    if not task.completed:
                        task.start_time = time.time()
                    new_tasks.append(task)

                # Batch insert all tasks at once
                self.beginInsertRows(QModelIndex(), 0, len(new_tasks) - 1)
                self._tasks.extend(new_tasks)
                self.endInsertRows()
        finally:
            self._loading = False

        self.avgTimeChanged.emit()
        self.totalEstimateChanged.emit()
        self.taskCountChanged.emit()


class TabModel(QAbstractListModel):
    """Qt model for managing multiple tabs in a project.

    Each tab contains its own TaskModel and DiagramModel data.
    """

    NameRole = Qt.UserRole + 1
    IndexRole = Qt.UserRole + 2
    CompletionRole = Qt.UserRole + 3
    ActiveTaskTitleRole = Qt.UserRole + 4
    PriorityRole = Qt.UserRole + 5
    PriorityTimeHoursRole = Qt.UserRole + 6
    PrioritySubjectiveValueRole = Qt.UserRole + 7
    PriorityScoreRole = Qt.UserRole + 8
    IncludeInPriorityPlotRole = Qt.UserRole + 9
    IconRole = Qt.UserRole + 10
    ColorRole = Qt.UserRole + 11
    PinnedRole = Qt.UserRole + 12
    KanbanStatusRole = Qt.UserRole + 13
    KanbanSlotHourRole = Qt.UserRole + 14
    KanbanDurationHoursRole = Qt.UserRole + 15

    scheduledGoalsChanged = Signal()
    tabsChanged = Signal()
    currentTabChanged = Signal()
    currentTabIndexChanged = Signal()
    recentTabsChanged = Signal()
    goalsChanged = Signal()
    assessmentChanged = Signal(int)
    kanbanChanged = Signal()
    priorityRanksChanged = Signal()
    priorityWeightsChanged = Signal()

    def __init__(self):
        super().__init__()
        self._tabs: List[Tab] = []
        self._current_tab_index: int = -1
        self._recent_tab_indices: List[int] = []
        self._priority_value_weight = 1.0
        self._priority_time_weight = 1.0
        for signal in (self.dataChanged, self.modelReset, self.rowsInserted, self.rowsRemoved, self.rowsMoved):
            signal.connect(self.scheduledGoalsChanged)
        self.dataChanged.connect(self.priorityRanksChanged)
        self.modelReset.connect(self.priorityRanksChanged)
        self.rowsInserted.connect(self.priorityRanksChanged)
        self.rowsRemoved.connect(self.priorityRanksChanged)
        self.rowsMoved.connect(self.priorityRanksChanged)

    @Property(float, notify=priorityWeightsChanged)
    def priorityValueWeight(self):
        return self._priority_value_weight

    @Property(float, notify=priorityWeightsChanged)
    def priorityTimeWeight(self):
        return self._priority_time_weight

    @Property(bool, notify=priorityRanksChanged)
    def hasIncludedPriorityTabs(self):
        """Return whether the priority plot has any included tabs."""
        return any(tab.include_in_priority_plot for tab in self._tabs)

    @Slot(float, float)
    def setPriorityWeights(self, value_weight, time_weight):
        weights = (normalize_priority_weight(value_weight), normalize_priority_weight(time_weight))
        if weights == (self._priority_value_weight, self._priority_time_weight):
            return
        self._priority_value_weight, self._priority_time_weight = weights
        self.recomputeAndSortPriorities()
        self.priorityWeightsChanged.emit()

    @Property('QVariantList', notify=priorityRanksChanged)
    def priorityRanks(self):
        """Score ranks by model row, shared by the plot and mindmap (0 = excluded)."""
        ordered = sorted((i for i, tab in enumerate(self._tabs) if tab.include_in_priority_plot),
                         key=lambda i: -self._tabs[i].priority_score)
        ranks = [0] * len(self._tabs)
        for rank, index in enumerate(ordered, 1):
            ranks[index] = rank
        return ranks

    def rowCount(self, parent: Optional[QModelIndex] = QModelIndex()) -> int:  # type: ignore[override]
        return len(self._tabs)

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):  # type: ignore[override]
        if not index.isValid() or not (0 <= index.row() < len(self._tabs)):
            return None

        tab = self._tabs[index.row()]
        if role == self.NameRole:
            return tab.name
        if role == self.IndexRole:
            return index.row()
        if role == self.CompletionRole:
            return self._calculateTabCompletion(tab)
        if role == self.ActiveTaskTitleRole:
            return self._getActiveTaskTitle(tab)
        if role == self.PriorityRole:
            return tab.priority
        if role == self.PriorityTimeHoursRole:
            return tab.priority_time_hours
        if role == self.PrioritySubjectiveValueRole:
            return tab.priority_subjective_value
        if role == self.PriorityScoreRole:
            return tab.priority_score
        if role == self.IncludeInPriorityPlotRole:
            return tab.include_in_priority_plot
        if role == self.IconRole:
            return tab.icon
        if role == self.ColorRole:
            return tab.color
        if role == self.PinnedRole:
            return tab.pinned
        if role == self.KanbanStatusRole:
            return tab.kanban_status
        if role == self.KanbanDurationHoursRole:
            return tab.kanban_duration_hours
        if role == self.KanbanSlotHourRole:
            return tab.kanban_slot_hour
        return None

    def roleNames(self) -> Dict[int, bytes]:  # type: ignore[override]
        return {
            self.NameRole: b"name",
            self.IndexRole: b"tabIndex",
            self.CompletionRole: b"completionPercent",
            self.ActiveTaskTitleRole: b"activeTaskTitle",
            self.PriorityRole: b"priority",
            self.PriorityTimeHoursRole: b"priorityTimeHours",
            self.PrioritySubjectiveValueRole: b"prioritySubjectiveValue",
            self.PriorityScoreRole: b"priorityScore",
            self.IncludeInPriorityPlotRole: b"includeInPriorityPlot",
            self.IconRole: b"icon",
            self.ColorRole: b"color",
            self.PinnedRole: b"pinned",
            self.KanbanStatusRole: b"kanbanStatus",
            self.KanbanSlotHourRole: b"kanbanSlotHour",
            self.KanbanDurationHoursRole: b"kanbanDurationHours",
        }

    @staticmethod
    def _normalizeKanbanStatus(status: str) -> str:
        normalized = str(status or "").strip().lower()
        if normalized in {"unscheduled", "todo", "ready", "in_progress", "done"}:
            return normalized
        return "todo"

    @staticmethod
    def _normalizeKanbanSlotHour(status: str, slot_hour: int) -> int:
        if status != "in_progress":
            return -1
        try:
            hour = int(slot_hour)
        except (TypeError, ValueError):
            return -1
        if 8 <= hour <= 17:
            return hour
        return -1

    @staticmethod
    def _normalizeAssessment(assessment: Any) -> Dict[str, Any]:
        source = assessment if isinstance(assessment, dict) else {}

        def normalized_rating(key: str) -> int:
            try:
                value = int(round(float(source.get(key, 1))))
            except (TypeError, ValueError):
                value = 1
            return max(1, min(10, value))

        return {
            "problemUnderstanding": normalized_rating("problemUnderstanding"),
            "outcomeUnderstanding": normalized_rating("outcomeUnderstanding"),
            "ambitionRaised": source.get("ambitionRaised") is True,
        }

    @staticmethod
    def _assessmentLevel(assessment: Any) -> int:
        normalized = TabModel._normalizeAssessment(assessment)
        ambition_value = 10 if normalized["ambitionRaised"] else 1
        score = (
            normalized["problemUnderstanding"]
            + normalized["outcomeUnderstanding"]
            + ambition_value
        ) / 3.0
        if score < 3:
            return 0
        if score < 5:
            return 1
        if score < 7:
            return 2
        if score < 9:
            return 3
        return 4

    @Property(int, notify=currentTabIndexChanged)
    def currentTabIndex(self) -> int:
        return self._current_tab_index

    @Property(str, notify=currentTabChanged)
    def currentTabName(self) -> str:
        if 0 <= self._current_tab_index < len(self._tabs):
            return self._tabs[self._current_tab_index].name
        return ""

    @Property(int, notify=tabsChanged)
    def tabCount(self) -> int:
        return len(self._tabs)

    @Property("QVariantList", notify=recentTabsChanged)
    def recentTabIndices(self) -> List[int]:
        return list(self._recent_tab_indices)

    def _emitRecentTabsChanged(self) -> None:
        self.recentTabsChanged.emit()

    def _setRecentTabIndices(self, indices: List[int]) -> None:
        normalized: List[int] = []
        for index in indices:
            if not isinstance(index, int):
                continue
            if index < 0 or index >= len(self._tabs):
                continue
            if index in normalized:
                continue
            normalized.append(index)
            if len(normalized) >= 5:
                break
        if normalized == self._recent_tab_indices:
            return
        self._recent_tab_indices = normalized
        self._emitRecentTabsChanged()

    def _recordRecentTab(self, index: int) -> None:
        """Record a node's owning tab, even if it is the active tab."""
        if index < 0 or index >= len(self._tabs):
            return
        merged = [index]
        for recent_index in self._recent_tab_indices:
            if recent_index != index:
                merged.append(recent_index)
        self._setRecentTabIndices(merged)

    def _calculateTabCompletion(self, tab: Tab) -> float:
        tasks = tab.tasks.get("tasks", []) if tab.tasks else []
        if not tasks:
            return 0.0
        completed = sum(1 for task in tasks if task.get("completed"))
        return (completed / len(tasks)) * 100.0

    def _getActiveTaskTitle(self, tab: Tab) -> str:
        """Get the title of the active (current) task for a tab."""
        if not tab.diagram or not tab.tasks:
            return ""
        current_task_index = tab.diagram.get("current_task_index", -1)
        if current_task_index < 0:
            return ""
        tasks = tab.tasks.get("tasks", [])
        if current_task_index < len(tasks):
            return tasks[current_task_index].get("title", "")
        return ""

    def _tabLinksToName(self, tab: Tab, target_name: str) -> bool:
        if not target_name:
            return False
        tasks = tab.tasks.get("tasks", []) if tab.tasks else []
        for task in tasks:
            if not isinstance(task, dict):
                continue
            if str(task.get("title", "")).strip() == target_name:
                return True
        return False

    @Slot(result=list)
    def getTabsLinkingToCurrentTab(self) -> List[Dict[str, Any]]:
        """Return tabs that contain a task linking to the current tab."""
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return []

        current_tab_name = self._tabs[self._current_tab_index].name.strip()
        if not current_tab_name:
            return []

        links: List[Dict[str, Any]] = []
        for idx, tab in enumerate(self._tabs):
            if idx == self._current_tab_index:
                continue
            if not self._tabLinksToName(tab, current_tab_name):
                continue
            links.append(
                {
                    "tabIndex": idx,
                    "name": tab.name,
                    "completionPercent": self._calculateTabCompletion(tab),
                    "activeTaskTitle": self._getActiveTaskTitle(tab),
                }
            )
        return links

    @Slot(result="QVariantList")
    def getPinnedTabIndices(self) -> List[int]:
        """Return pinned tab indices in their current manual order."""
        return [index for index, tab in enumerate(self._tabs) if bool(getattr(tab, "pinned", False))]

    @Slot(int, result="QVariantMap")
    def getTabSummary(self, index: int) -> Dict[str, Any]:
        """Return a QML-friendly summary for one tab."""
        if index < 0 or index >= len(self._tabs):
            return {}
        tab = self._tabs[index]
        return {
            "tabIndex": index,
            "id": tab.id,
            "name": tab.name,
            "completionPercent": self._calculateTabCompletion(tab),
            "activeTaskTitle": self._getActiveTaskTitle(tab),
            "priorityScore": tab.priority_score,
            "includeInPriorityPlot": tab.include_in_priority_plot,
            "icon": tab.icon,
            "color": tab.color,
            "pinned": tab.pinned,
            "goalStartDate": tab.goal_start_date,
            "goalEndDate": tab.goal_end_date,
            "kanbanStatus": tab.kanban_status,
            "kanbanSlotHour": tab.kanban_slot_hour,
            "kanbanDurationHours": tab.kanban_duration_hours,
        }

    @staticmethod
    def normalizeGoalRange(start, end):
        try:
            if not isinstance(start, str) or not isinstance(end, str):
                return None, None
            first, last = date.fromisoformat(start), date.fromisoformat(end)
            if first.isoformat() != start or last.isoformat() != end or last < first:
                return None, None
            return start, end
        except ValueError:
            return None, None

    @Property("QVariantList", notify=scheduledGoalsChanged)
    def scheduledGoals(self):
        return sorted([
            {"id": tab.id, "name": tab.name, "color": tab.color,
             "startDate": tab.goal_start_date, "endDate": tab.goal_end_date}
            for tab in self._tabs if tab.goal_start_date and tab.goal_end_date
        ], key=lambda goal: (goal["startDate"], goal["name"], goal["id"]))

    @Slot(str, result=int)
    def goalIndex(self, goal_id):
        return next((i for i, tab in enumerate(self._tabs) if tab.id == goal_id), -1)

    @Slot(str, str, str, result=bool)
    def setGoalRange(self, goal_id, start, end):
        index = self.goalIndex(goal_id)
        start, end = self.normalizeGoalRange(start, end)
        if index < 0 or start is None:
            return False
        tab = self._tabs[index]
        tab.goal_start_date, tab.goal_end_date = start, end
        self.scheduledGoalsChanged.emit()
        return True

    @Slot(str, result=bool)
    def clearGoalRange(self, goal_id):
        index = self.goalIndex(goal_id)
        if index < 0:
            return False
        self._tabs[index].goal_start_date = None
        self._tabs[index].goal_end_date = None
        self.scheduledGoalsChanged.emit()
        return True

    @Slot(str, str, str, result=str)
    def createScheduledGoal(self, name, start, end):
        start, end = self.normalizeGoalRange(start, end)
        if not name.strip() or start is None:
            return ""
        self.addTab(name)
        goal_id = self._tabs[-1].id
        self.setGoalRange(goal_id, start, end)
        return goal_id

    @Slot(str)
    def addTab(self, name: str = "") -> None:
        """Add a new empty tab."""
        if not name or not name.strip():
            name = f"Goal {len(self._tabs) + 1}"

        new_tab = Tab(
            name=name.strip(),
            tasks={"tasks": []},
            diagram={"items": [], "edges": [], "strokes": []}
        )
        new_tab.priority_score = self._computePriorityScore(new_tab.priority_subjective_value,
                                                          new_tab.priority_time_hours)

        self.beginInsertRows(QModelIndex(), len(self._tabs), len(self._tabs))
        self._tabs.append(new_tab)
        first_tab = self._current_tab_index < 0
        if first_tab:
            self._current_tab_index = 0
        self.endInsertRows()
        self.tabsChanged.emit()
        if first_tab:
            self.currentTabIndexChanged.emit()
            self.currentTabChanged.emit()
        self._emitRecentTabsChanged()

    @Slot(str, str, int, result=int)
    def createTabAtKanbanPlacement(self, name: str, status: str, slot_hour: int) -> int:
        """Create a tab and place it on the kanban board."""
        self.addTab(name)
        created_index = len(self._tabs) - 1
        self.setKanbanPlacement(created_index, status, slot_hour)
        return created_index

    @Slot(int)
    def removeTab(self, index: int) -> None:
        """Remove a tab, allowing an empty project."""
        if index < 0 or index >= len(self._tabs):
            return

        previous_current_index = self._current_tab_index
        self.beginRemoveRows(QModelIndex(), index, index)
        self._tabs.pop(index)
        # Observers of rowsRemoved must see the surviving goal (or -1) already.
        if self._current_tab_index >= len(self._tabs):
            self._current_tab_index = len(self._tabs) - 1
        elif self._current_tab_index > index:
            self._current_tab_index -= 1
        self.endRemoveRows()

        if self._current_tab_index != previous_current_index or index == previous_current_index:
            self.currentTabIndexChanged.emit()
            self.currentTabChanged.emit()

        self.tabsChanged.emit()
        updated_recent_indices: List[int] = []
        for recent_index in self._recent_tab_indices:
            if recent_index == index:
                continue
            if recent_index > index:
                updated_recent_indices.append(recent_index - 1)
            else:
                updated_recent_indices.append(recent_index)
        self._setRecentTabIndices(updated_recent_indices)

    @Slot(int, str)
    def renameTab(self, index: int, name: str) -> None:
        """Rename a tab."""
        if index < 0 or index >= len(self._tabs):
            return
        if not name or not name.strip():
            return

        self._tabs[index].name = name.strip()
        model_index = self.index(index, 0)
        self.dataChanged.emit(model_index, model_index, [self.NameRole])
        if index == self._current_tab_index:
            self.currentTabChanged.emit()

    @Slot(int, str, int, result=bool)
    def setKanbanPlacement(self, index: int, status: str, slot_hour: int = -1) -> bool:
        """Set the manual kanban placement for a tab."""
        if index < 0 or index >= len(self._tabs):
            return False
        normalized_status = self._normalizeKanbanStatus(status)
        normalized_slot = self._normalizeKanbanSlotHour(normalized_status, slot_hour)
        tab = self._tabs[index]
        if normalized_status == 'in_progress' and (normalized_slot < 8 or normalized_slot + tab.kanban_duration_hours > 18):
            return False
        if tab.kanban_status == normalized_status and tab.kanban_slot_hour == normalized_slot:
            return True
        if normalized_status == 'unscheduled':
            tab.kanban_added_at = None
        elif tab.kanban_status == 'unscheduled':
            tab.kanban_added_at = time.time()
        tab.kanban_status = normalized_status
        tab.kanban_slot_hour = normalized_slot
        model_index = self.index(index, 0)
        self.dataChanged.emit(model_index, model_index, [self.KanbanStatusRole, self.KanbanSlotHourRole])
        self.kanbanChanged.emit()
        return True

    @Slot(int, int, result=bool)
    def setKanbanDuration(self, index: int, duration: int) -> bool:
        if not 0 <= index < len(self._tabs) or type(duration) is not int or not 1 <= duration <= 10:
            return False
        tab = self._tabs[index]
        if tab.kanban_status == 'in_progress' and tab.kanban_slot_hour + duration > 18:
            return False
        if tab.kanban_duration_hours != duration:
            tab.kanban_duration_hours = duration
            self.dataChanged.emit(self.index(index, 0), self.index(index, 0), [self.KanbanDurationHoursRole])
            self.kanbanChanged.emit()
        return True

    def _emitKanbanRowsChanged(self, rows: List[int]) -> None:
        if not rows:
            return
        for row in sorted(set(rows)):
            model_index = self.index(row, 0)
            self.dataChanged.emit(model_index, model_index, [self.KanbanStatusRole, self.KanbanSlotHourRole])
        self.kanbanChanged.emit()

    @Slot(int, result=bool)
    def postponeInProgressFromSlot(self, start_hour: int) -> bool:
        """Move scheduled in-progress tabs at start_hour and later one visible slot later."""
        try:
            start = int(start_hour)
        except (TypeError, ValueError):
            return False
        if start < 8 or start > 17:
            return False

        changed_rows: List[int] = []
        for row, tab in enumerate(self._tabs):
            if tab.kanban_status != "in_progress":
                continue
            if tab.kanban_slot_hour < start or tab.kanban_slot_hour + tab.kanban_duration_hours >= 18:
                continue
            tab.kanban_slot_hour += 1
            changed_rows.append(row)

        self._emitKanbanRowsChanged(changed_rows)
        return bool(changed_rows)

    @Slot(str, int, result=bool)
    def clearKanbanLane(self, status: str, slot_hour: int = -1) -> bool:
        """Move all tabs in a kanban lane or time slot back to Todo."""
        normalized_status = self._normalizeKanbanStatus(status)
        if normalized_status == "todo":
            return False
        try:
            requested_slot = int(slot_hour)
        except (TypeError, ValueError):
            requested_slot = -1
        normalized_slot = self._normalizeKanbanSlotHour(normalized_status, slot_hour)
        all_in_progress_slots = normalized_status == "in_progress" and requested_slot == -1

        changed_rows: List[int] = []
        for row, tab in enumerate(self._tabs):
            if tab.kanban_status != normalized_status:
                continue
            if (
                normalized_status == "in_progress"
                and not all_in_progress_slots
                and not tab.kanban_slot_hour <= normalized_slot < tab.kanban_slot_hour + tab.kanban_duration_hours
            ):
                continue
            tab.kanban_status = "todo"
            tab.kanban_slot_hour = -1
            changed_rows.append(row)

        self._emitKanbanRowsChanged(changed_rows)
        return bool(changed_rows)

    @Slot(str, int, result=bool)
    def moveKanbanLaneBack(self, status: str, slot_hour: int = -1) -> bool:
        """Move all tabs in a lane one step earlier in the kanban workflow."""
        normalized_status = self._normalizeKanbanStatus(status)
        if normalized_status == "todo":
            return False
        try:
            requested_slot = int(slot_hour)
        except (TypeError, ValueError):
            requested_slot = -1
        normalized_slot = self._normalizeKanbanSlotHour(normalized_status, slot_hour)
        all_in_progress_slots = normalized_status == "in_progress" and requested_slot == -1

        if normalized_status == "ready":
            target_status = "todo"
            target_slot = -1
        elif normalized_status == "in_progress":
            target_status = "ready"
            target_slot = -1
        else:
            target_status = "in_progress"
            target_slot = 17

        changed_rows: List[int] = []
        for row, tab in enumerate(self._tabs):
            if tab.kanban_status != normalized_status:
                continue
            if (
                normalized_status == "in_progress"
                and not all_in_progress_slots
                and not tab.kanban_slot_hour <= normalized_slot < tab.kanban_slot_hour + tab.kanban_duration_hours
            ):
                continue
            if tab.kanban_status == target_status and tab.kanban_slot_hour == target_slot:
                continue
            if target_status == "in_progress" and target_slot + tab.kanban_duration_hours > 18:
                continue
            tab.kanban_status = target_status
            tab.kanban_slot_hour = target_slot
            changed_rows.append(row)

        self._emitKanbanRowsChanged(changed_rows)
        return bool(changed_rows)

    @Slot(int, int)
    def setPriority(self, index: int, priority: int) -> None:
        """Set the priority for a tab (0 = none, 1-3 = priority levels)."""
        if index < 0 or index >= len(self._tabs):
            return
        if priority < 0 or priority > 3:
            return

        self._tabs[index].priority = priority
        model_index = self.index(index, 0)
        self.dataChanged.emit(model_index, model_index, [self.PriorityRole])

    def _normalizeTabColor(self, color: str) -> str:
        color_text = str(color or "").strip()
        if not color_text:
            return ""
        parsed_color = QColor(color_text)
        if not parsed_color.isValid():
            return ""
        return parsed_color.name(QColor.HexRgb)

    @Slot(int, str)
    def setTabIcon(self, index: int, icon: str) -> None:
        """Set a tab icon glyph/text."""
        if index < 0 or index >= len(self._tabs):
            return
        normalized = str(icon or "").strip()
        if self._tabs[index].icon == normalized:
            return
        self._tabs[index].icon = normalized
        model_index = self.index(index, 0)
        self.dataChanged.emit(model_index, model_index, [self.IconRole])

    @Slot(int, str)
    def setTabColor(self, index: int, color: str) -> None:
        """Set a tab accent color using any valid Qt color string."""
        if index < 0 or index >= len(self._tabs):
            return
        normalized = self._normalizeTabColor(color)
        if self._tabs[index].color == normalized:
            return
        self._tabs[index].color = normalized
        model_index = self.index(index, 0)
        self.dataChanged.emit(model_index, model_index, [self.ColorRole])

    @Slot(int, bool)
    def setTabPinned(self, index: int, pinned: bool) -> None:
        """Persist whether a tab should appear in the pinned quick-access section."""
        if index < 0 or index >= len(self._tabs):
            return
        normalized = bool(pinned)
        if self._tabs[index].pinned == normalized:
            return
        self._tabs[index].pinned = normalized
        model_index = self.index(index, 0)
        self.dataChanged.emit(model_index, model_index, [self.PinnedRole])

    @Slot(int, result="QVariant")
    def getGoals(self, index: int):
        """Return a copy of the goals list for the tab at *index*."""
        if index < 0 or index >= len(self._tabs):
            return []
        return list(self._tabs[index].goals)

    @Slot(int, str)
    def addGoal(self, index: int, text: str) -> None:
        """Append a new unchecked goal to the tab at *index*."""
        text = str(text or "").strip()
        if not text or index < 0 or index >= len(self._tabs):
            return
        self._tabs[index].goals.append({"text": text, "checked": False})
        self.goalsChanged.emit()

    @Slot(int, int)
    def toggleGoal(self, index: int, goal_index: int) -> None:
        """Toggle the checked state of a goal."""
        if index < 0 or index >= len(self._tabs):
            return
        goals = self._tabs[index].goals
        if goal_index < 0 or goal_index >= len(goals):
            return
        goals[goal_index]["checked"] = not goals[goal_index].get("checked", False)
        self.goalsChanged.emit()

    @Slot(int, int)
    def removeGoal(self, index: int, goal_index: int) -> None:
        """Remove a goal by index."""
        if index < 0 or index >= len(self._tabs):
            return
        goals = self._tabs[index].goals
        if goal_index < 0 or goal_index >= len(goals):
            return
        goals.pop(goal_index)
        self.goalsChanged.emit()

    @Slot(int, result="QVariant")
    def getAssessment(self, index: int):
        """Return normalized readiness-assessment answers for a tab."""
        if index < 0 or index >= len(self._tabs):
            return self._normalizeAssessment(None)
        return dict(self._normalizeAssessment(self._tabs[index].assessment))

    @Slot(int, result=int)
    def getAssessmentLevel(self, index: int) -> int:
        """Return the tab's readiness expression level from 0 (sour) to 4."""
        if index < 0 or index >= len(self._tabs):
            return 0
        return self._assessmentLevel(self._tabs[index].assessment)

    @Slot(int, int, int, bool)
    def setAssessment(
        self,
        index: int,
        problem_understanding: int,
        outcome_understanding: int,
        ambition_raised: bool,
    ) -> None:
        """Update a tab's readiness assessment and notify the QML controls."""
        if index < 0 or index >= len(self._tabs):
            return
        normalized = self._normalizeAssessment({
            "problemUnderstanding": problem_understanding,
            "outcomeUnderstanding": outcome_understanding,
            "ambitionRaised": ambition_raised,
        })
        if self._normalizeAssessment(self._tabs[index].assessment) == normalized:
            return
        self._tabs[index].assessment = normalized
        self.assessmentChanged.emit(index)

    def _computePriorityScore(self, value: float, time_hours: float) -> float:
        return compute_priority_score(value, time_hours,
                                      self._priority_value_weight, self._priority_time_weight)

    @Slot(int, float, float)
    def setPriorityPoint(self, index: int, time_hours: float, subjective_value: float) -> None:
        """Set tab priority plot coordinates, recompute scores, and auto-sort tabs."""
        if index < 0 or index >= len(self._tabs):
            return

        tab = self._tabs[index]
        if not tab.include_in_priority_plot:
            return
        tab.priority_time_hours = clamp_time_hours(time_hours)
        tab.priority_subjective_value = clamp_subjective_value(subjective_value)
        self.recomputeAndSortPriorities()

    @Slot()
    def deflatePriorityValues(self) -> None:
        """Spread included subjective values over 2–8 and leave excluded tabs alone."""
        included_tabs = [tab for tab in self._tabs if tab.include_in_priority_plot]
        if not included_tabs:
            return

        values = [tab.priority_subjective_value for tab in included_tabs]
        minimum = min(values)
        maximum = max(values)
        if math.isclose(minimum, maximum, rel_tol=0.0, abs_tol=1e-12):
            for tab in included_tabs:
                tab.priority_subjective_value = 5.0
        else:
            scale = 6.0 / (maximum - minimum)
            for tab in included_tabs:
                tab.priority_subjective_value = 2.0 + (tab.priority_subjective_value - minimum) * scale

        self.recomputeAndSortPriorities()

    @Slot(int, bool)
    def setIncludeInPriorityPlot(self, index: int, include: bool) -> None:
        """Include or exclude a tab from priority-plot scoring and plotting."""
        if index < 0 or index >= len(self._tabs):
            return
        tab = self._tabs[index]
        include_flag = bool(include)
        if tab.include_in_priority_plot == include_flag:
            return
        tab.include_in_priority_plot = include_flag
        self.recomputeAndSortPriorities()

    @Slot()
    def recomputeAndSortPriorities(self) -> None:
        """Recompute all priority scores and keep tabs sorted by score descending."""
        if not self._tabs:
            return

        current_tab = self._tabs[self._current_tab_index]
        recent_tabs = [
            self._tabs[index]
            for index in self._recent_tab_indices
            if 0 <= index < len(self._tabs)
        ]
        for tab in self._tabs:
            if tab.include_in_priority_plot:
                tab.priority_score = self._computePriorityScore(
                    tab.priority_subjective_value,
                    tab.priority_time_hours,
                )
            else:
                tab.priority_score = 0.0

        indexed_tabs = list(enumerate(self._tabs))
        indexed_tabs.sort(
            key=lambda item: (
                0 if item[1].include_in_priority_plot else 1,
                -item[1].priority_score,
                item[0],
            )
        )
        sorted_tabs = [item[1] for item in indexed_tabs]
        if sorted_tabs == self._tabs:
            model_index = self.index(0, 0)
            end_index = self.index(len(self._tabs) - 1, 0)
            self.dataChanged.emit(
                model_index,
                end_index,
                [
                    self.PriorityTimeHoursRole,
                    self.PrioritySubjectiveValueRole,
                    self.PriorityScoreRole,
                    self.IncludeInPriorityPlotRole,
                ],
            )
            return

        self.beginResetModel()
        self._tabs = sorted_tabs
        self.endResetModel()

        self._current_tab_index = self._tabs.index(current_tab)
        self._setRecentTabIndices([
            self._tabs.index(tab)
            for tab in recent_tabs
            if tab in self._tabs
        ])
        self.tabsChanged.emit()
        self.currentTabIndexChanged.emit()
        self.currentTabChanged.emit()

    @Slot(int)
    def setCurrentTab(self, index: int) -> None:
        """Switch to a different tab."""
        if index < 0 or index >= len(self._tabs):
            return
        if index == self._current_tab_index:
            return

        previous_index = self._current_tab_index
        self._current_tab_index = index
        self.currentTabIndexChanged.emit()
        self.currentTabChanged.emit()
        # A direct tab switch keeps the destination out of quick access;
        # node visits may add it back without switching the active tab.
        self._setRecentTabIndices([previous_index] + [
            recent for recent in self._recent_tab_indices if recent != index
        ])

    def getCurrentTabData(self) -> Optional[Tab]:
        """Get the current goal, or None for an empty project."""
        if 0 <= self._current_tab_index < len(self._tabs):
            return self._tabs[self._current_tab_index]
        return None

    def setCurrentTabData(self, tasks: Dict[str, Any], diagram: Dict[str, Any]) -> None:
        """Update the current tab's data."""
        if 0 <= self._current_tab_index < len(self._tabs):
            self._tabs[self._current_tab_index].tasks = tasks
            self._tabs[self._current_tab_index].diagram = diagram
            model_index = self.index(self._current_tab_index, 0)
            self.dataChanged.emit(model_index, model_index, [self.CompletionRole, self.ActiveTaskTitleRole])

    def setTabData(self, index: int, tasks: Dict[str, Any], diagram: Dict[str, Any]) -> None:
        """Update a specific tab's data."""
        if 0 <= index < len(self._tabs):
            self._tabs[index].tasks = tasks
            self._tabs[index].diagram = diagram
            model_index = self.index(index, 0)
            self.dataChanged.emit(model_index, model_index, [self.CompletionRole, self.ActiveTaskTitleRole])

    def updateCurrentTabTasks(self, tasks: Dict[str, Any]) -> None:
        """Update only the current tab's tasks data."""
        if 0 <= self._current_tab_index < len(self._tabs):
            self._tabs[self._current_tab_index].tasks = tasks
            model_index = self.index(self._current_tab_index, 0)
            self.dataChanged.emit(model_index, model_index, [self.CompletionRole, self.ActiveTaskTitleRole])

    def getAllTabs(self) -> List[Tab]:
        """Get all tabs."""
        return self._tabs

    def restoreMindmapTabs(self, tabs: List[Tab], active_tab: int) -> None:
        """Publish a mindmap history transaction without normalizing existing tabs."""
        recent_ids = [self._tabs[index].id for index in self._recent_tab_indices]
        self.beginResetModel()
        self._tabs = tabs
        for tab in self._tabs:
            tab.priority_score = (self._computePriorityScore(tab.priority_subjective_value,
                                                            tab.priority_time_hours)
                                  if tab.include_in_priority_plot else 0.0)
        self._current_tab_index = max(0, min(active_tab, len(tabs) - 1)) if tabs else -1
        self._recent_tab_indices = [index for tab_id in recent_ids
                                    for index, tab in enumerate(tabs) if tab.id == tab_id]
        self.endResetModel()
        self.tabsChanged.emit()
        self.currentTabIndexChanged.emit()
        self.currentTabChanged.emit()
        self._emitRecentTabsChanged()

    def setTabs(self, tabs: List[Tab], active_tab: int = 0, priority_scoring=None) -> None:
        """Replace all tabs with new data."""
        self.beginResetModel()
        if priority_scoring is not None:
            scoring = priority_scoring if isinstance(priority_scoring, dict) else {}
            self._priority_value_weight = normalize_priority_weight(scoring.get("value_weight", 1.0))
            self._priority_time_weight = normalize_priority_weight(scoring.get("time_weight", 1.0))
        self._tabs = tabs
        for tab in self._tabs:
            from actiondraw.actionpaint import normalize_action_paint_state

            tab.action_paint = normalize_action_paint_state(getattr(tab, "action_paint", None))
            from actiondraw.causal_model import normalize_causal_model_state
            tab.causal_model = normalize_causal_model_state(getattr(tab, "causal_model", None))
            tab.markdown_tabs = normalize_editor_tabs(getattr(tab, "markdown_tabs", []), fallback_text="")
            tab.priority_time_hours = clamp_time_hours(getattr(tab, "priority_time_hours", 1.01))
            tab.priority_subjective_value = clamp_subjective_value(getattr(tab, "priority_subjective_value", 1.0))
            tab.include_in_priority_plot = bool(getattr(tab, "include_in_priority_plot", True))
            if tab.include_in_priority_plot:
                tab.priority_score = self._computePriorityScore(
                    tab.priority_subjective_value,
                    tab.priority_time_hours,
                )
            else:
                tab.priority_score = 0.0
            tab.icon = str(getattr(tab, "icon", "") or "").strip()
            tab.color = self._normalizeTabColor(getattr(tab, "color", ""))
            tab.pinned = bool(getattr(tab, "pinned", False))
            tab.assessment = self._normalizeAssessment(getattr(tab, "assessment", None))
            tab.kanban_status = self._normalizeKanbanStatus(getattr(tab, "kanban_status", "todo"))
            tab.kanban_slot_hour = self._normalizeKanbanSlotHour(
                tab.kanban_status,
                getattr(tab, "kanban_slot_hour", -1),
            )
            duration = getattr(tab, 'kanban_duration_hours', 1)
            limit = 18 - tab.kanban_slot_hour if tab.kanban_status == 'in_progress' and tab.kanban_slot_hour >= 8 else 10
            tab.kanban_duration_hours = duration if type(duration) is int and 1 <= duration <= limit else 1
        # Reset observers must see the new tabs and their valid active index together.
        if active_tab < 0 or active_tab >= len(self._tabs):
            active_tab = 0 if self._tabs else -1
        self._current_tab_index = active_tab
        self._recent_tab_indices = []
        self.endResetModel()

        self.priorityWeightsChanged.emit()
        self.tabsChanged.emit()
        self.currentTabIndexChanged.emit()
        self.currentTabChanged.emit()
        self._emitRecentTabsChanged()

    def clear(self) -> None:
        """Reset to an empty project."""
        self.setTabs([], -1, priority_scoring={})

    @Slot(int, int)
    def moveTab(self, from_index: int, to_index: int) -> None:
        """Move a tab to a new index."""
        if from_index == to_index:
            return
        if not (0 <= from_index < len(self._tabs) and 0 <= to_index < len(self._tabs)):
            return

        destination = to_index + 1 if to_index > from_index else to_index
        self.beginMoveRows(QModelIndex(), from_index, from_index, QModelIndex(), destination)
        tab = self._tabs.pop(from_index)
        self._tabs.insert(to_index, tab)
        self.endMoveRows()

        if self._current_tab_index == from_index:
            self._current_tab_index = to_index
            self.currentTabIndexChanged.emit()
            self.currentTabChanged.emit()
        elif from_index < self._current_tab_index <= to_index:
            self._current_tab_index -= 1
            self.currentTabIndexChanged.emit()
        elif to_index <= self._current_tab_index < from_index:
            self._current_tab_index += 1
            self.currentTabIndexChanged.emit()

        updated_recent_indices: List[int] = []
        for recent_index in self._recent_tab_indices:
            if recent_index == from_index:
                updated_recent_indices.append(to_index)
            elif from_index < recent_index <= to_index:
                updated_recent_indices.append(recent_index - 1)
            elif to_index <= recent_index < from_index:
                updated_recent_indices.append(recent_index + 1)
            else:
                updated_recent_indices.append(recent_index)
        self._setRecentTabIndices(updated_recent_indices)


class ProjectManager(QObject):
    """Manager for saving and loading project files.

    Project files are JSON files containing:
    - v1.0: Task list data and diagram data (single tab)
    - v1.1: Multiple tabs, each with its own tasks and diagram data
    """

    PROJECT_VERSION = "1.1"
    ENCRYPTED_PROJECT_VERSION = "1.2"
    MAX_RECENT_PROJECTS = 8

    projectAccessEnding = Signal()  # Revoke remote access before replacing plaintext.
    saveCompleted = Signal(str)  # Emitted with file path after successful save
    loadCompleted = Signal(str)  # Emitted with file path after successful load
    errorOccurred = Signal(str)  # Emitted with error message on failure
    frequentProjectsChanged = Signal()
    recentProjectsChanged = Signal()  # Emitted when recent projects list changes
    currentFilePathChanged = Signal()  # Emitted when current file path changes
    workspaceMarkdownTabsChanged = Signal()
    currentTabMarkdownTabsChanged = Signal()
    sidebarExpandedChanged = Signal()
    ntfySettingsChanged = Signal()
    testNotificationCompleted = Signal(bool, str, arguments=["success", "message"])
    canGoBackChanged = Signal()
    tabSwitched = Signal()  # Emitted when switching to a different tab
    mindmapVisibleChanged = Signal()
    kanbanBoardRequested = Signal()
    kanbanChanged = Signal()
    taskDrillRequested = Signal(int, arguments=["taskIndex"])
    taskReminderDue = Signal(int, int, str, bool, arguments=["tabIndex", "taskIndex", "taskTitle", "sendNotification"])
    mindmapReminderDue = Signal(str, str, bool, arguments=["nodeId", "title", "sendNotification"])
    standaloneRemindersChanged = Signal()
    dayPrioritiesChanged = Signal()
    dayPrioritiesReset = Signal()
    standaloneReminderDue = Signal(str, bool, arguments=["title", "sendNotification"])
    dueReminder = Signal("QVariantMap", arguments=["reminder"])
    taskContractBreached = Signal(
        int,
        int,
        str,
        str,
        str,
        arguments=["tabIndex", "taskIndex", "taskTitle", "punishment", "deadlineText"],
    )
    yubiKeyInteractionStarted = Signal(str, arguments=["message"])
    yubiKeyInteractionFinished = Signal()

    def __init__(self, task_model: TaskModel, diagram_model_or_manager, tab_model: Optional["TabModel"] = None):
        """Initialize ProjectManager.

        Args:
            task_model: The TaskModel instance.
            diagram_model_or_manager: Either a DiagramModel directly or an
                ActionDrawManager (for backwards compatibility).
            tab_model: Optional TabModel for multi-tab support.
        """
        super().__init__()
        self._task_model = task_model
        # Support both DiagramModel directly and ActionDrawManager (backwards compat)
        if hasattr(diagram_model_or_manager, 'diagram_model'):
            self._diagram_model = diagram_model_or_manager.diagram_model
        else:
            self._diagram_model = diagram_model_or_manager
        self._tab_model = tab_model
        set_tab_model = getattr(self._diagram_model, "setTabModel", None)
        if callable(set_tab_model):
            set_tab_model(self._tab_model)
        self._current_file_path: str = ""
        self._settings = QSettings("ProgressTracker", "ProgressTracker")
        self._sidebar_expanded = self._load_sidebar_expanded_setting()
        self._recent_projects: List[str] = self._load_recent_projects()
        self._project_open_counts = self._load_project_open_counts()
        self._standalone_reminders: List[StandaloneReminder] = []
        self._day_priorities = DayPriorities()
        self._due_reminders: Dict[str, Dict[str, Any]] = {}
        self.projectAccessEnding.connect(self._due_reminders.clear)
        self._navigation_back_stack: List[NavigationSnapshot] = []
        self._restoring_navigation = False
        self._reminder_timer = QTimer(self)
        self._reminder_timer.timeout.connect(self._processReminderTimers)
        self._reminder_timer.start(1000)
        self._task_model.taskReminderDue.connect(self._onCurrentTabReminderDue)
        self._task_model.taskReminderTriggered.connect(self._onCurrentTaskReminderTriggered)
        self._task_model.taskContractBreached.connect(self._onCurrentTabContractBreached)
        if self._tab_model is not None:
            self._task_model.taskCompletionChanged.connect(self._refreshCurrentTabTasks)
            self._task_model.taskCountChanged.connect(self._refreshCurrentTabTasks)
            self._task_model.taskRenamed.connect(self._refreshCurrentTabTasks)
            self._task_model.taskReminderChanged.connect(self._refreshCurrentTabTasks)
            self._task_model.taskContractChanged.connect(self._refreshCurrentTabTasks)
            self._tab_model.rowsRemoved.connect(self._clearNavigationHistory)
            self._tab_model.rowsMoved.connect(self._clearNavigationHistory)
            self._tab_model.modelReset.connect(self._clearNavigationHistory)
            # Connect diagram model's currentTaskChanged to update tab sidebar
            if hasattr(self._diagram_model, 'currentTaskChanged'):
                self._diagram_model.currentTaskChanged.connect(self._refreshCurrentTabDiagram)
        self._cached_encryption_credentials: Optional[EncryptionCredentials] = None
        self._cached_key_material: Optional[DerivedKeyMaterial] = None
        self._cached_encryption_file_path: str = ""
        self._workspace_markdown_tabs = normalize_editor_tabs([], fallback_text="")
        self._mindmap_visible = True
        self.mindmap = MindMapController(self._tab_model, self)
        self.mindmap.migrate_causal_diagrams()
        self.mindmap.exchange_tabs = self._exchangeMindmapTabs
        self.mindmap.tabActivated.connect(self.openMindmapTab)
        self.mindmap.parentContextRequested.connect(self.openNodeParent)
        self.mindmap.errorOccurred.connect(self.errorOccurred)
        self.mindmap.planChanged.connect(self.kanbanChanged)
        self._last_saved_snapshot = self._serialize_project_payload(self._build_project_data())

    def scrubProjectData(self) -> None:
        """Best-effort scrub of plaintext project data from memory.

        Zeros the derived key in-place (bytearray), drops all references
        to plaintext task/diagram/tab data, and forces garbage collection.
        """
        import gc

        self.projectAccessEnding.emit()
        # Zero the derived key — this is the one thing we can reliably scrub.
        if self._cached_key_material is not None:
            self._cached_key_material.scrub()
            self._cached_key_material = None
        self._cached_encryption_credentials = None
        self._cached_encryption_file_path = ""

        # Drop the last-saved snapshot (contains full serialized plaintext).
        self._last_saved_snapshot = ""
        self._workspace_markdown_tabs = normalize_editor_tabs([], fallback_text="")
        self.workspaceMarkdownTabsChanged.emit()
        self.currentTabMarkdownTabsChanged.emit()
        self._standalone_reminders = []
        self._reset_day_priorities()

        # Clear live models (drops references to Task/DiagramItem objects).
        self._task_model.clear()
        self._diagram_model.from_dict({"items": [], "edges": [], "strokes": []})
        if self._tab_model is not None:
            self._tab_model.clear()

        self.mindmap.load()
        self._setMindmapVisible(False)

        # Clear navigation history.
        self._navigation_back_stack.clear()

        # Force GC to reclaim the now-unreferenced objects promptly.
        gc.collect()

    def _reset_day_priorities(self, payload=None):
        self._day_priorities = DayPriorities(payload)
        self.dayPrioritiesReset.emit()
        self.dayPrioritiesChanged.emit()

    def _day_priority_activities(self, day):
        if not DayPriorities.valid_date(day):
            return {}
        goals = self._tab_model.scheduledGoals if self._tab_model is not None else []
        return {goal['id']: goal['name'] for goal in goals + self.mindmap.plannedGoals
                if goal['startDate'] == goal['endDate'] == day}

    @Slot(str, result='QVariantList')
    def dayPriorityEntries(self, day):
        return self._day_priorities.entries(day, self._day_priority_activities(day))

    @Slot(str, str, int, result=bool)
    def setDayPriorityRank(self, day, activity_id, rank):
        activities = self._day_priority_activities(day)
        if activity_id in activities and self._day_priorities.set_rank(day, activities, activity_id, rank):
            self.dayPrioritiesChanged.emit()
            return True
        return False

    @Slot(str, str, int, float, result=bool)
    def setDayPriorityPoint(self, day, activity_id, minutes, value):
        if (activity_id in self._day_priority_activities(day)
                and self._day_priorities.set_point(day, activity_id, minutes, value)):
            self.dayPrioritiesChanged.emit()
            return True
        return False

    @Slot(str, result=bool)
    def applyDayPlotOrder(self, day):
        activities = self._day_priority_activities(day)
        if activities and self._day_priorities.apply_plot_order(day, activities):
            self.dayPrioritiesChanged.emit()
            return True
        return False

    @Property(bool, notify=mindmapVisibleChanged)
    def mindmapVisible(self) -> bool:
        return self._mindmap_visible

    def _setMindmapVisible(self, visible: bool) -> None:
        if self._mindmap_visible != visible:
            self._mindmap_visible = visible
            self.mindmapVisibleChanged.emit()

    @Slot()
    def showMindmap(self) -> None:
        self._saveCurrentTabState()
        self.mindmap.set_scope()
        self._setMindmapVisible(True)

    @Slot()
    def showTabMindmap(self) -> None:
        if self._tab_model is None:
            return
        self._saveCurrentTabState()
        tab = self._tab_model.getCurrentTabData()
        if tab is None:
            return
        self.mindmap.set_scope(tab.id)
        self._setMindmapVisible(True)

    @Slot()
    def showTabCanvas(self) -> None:
        self.mindmap.clearCalendarFilter()
        self._setMindmapVisible(False)

    @Slot(result='QStringList')
    def addActionPaintToMindmap(self):
        """Import the current tab's Action Paint list as ordered sibling nodes."""
        if self._tab_model is None:
            return []
        from actiondraw.actionpaint import normalize_action_paint_state

        tab = self._tab_model.getCurrentTabData()
        if tab is None:
            return []
        titles = [action['text'] for action in normalize_action_paint_state(tab.action_paint)['actions']]
        if not titles:
            return []
        parent_id = next((key for key, value in self.mindmap.links.items() if value == tab.id), None)
        if parent_id is None:
            return []
        self.showTabMindmap()
        return self.mindmap.add_siblings(parent_id, titles)

    @Slot(str, result='QStringList')
    @Slot(str, 'QStringList', result='QStringList')
    def addCausalModelToMindmap(self, owner_id, action_ids=None):
        """Copy pending actions beneath the diagram's canonical owner."""
        created = self.mindmap.import_causal_actions(owner_id, action_ids)
        if created:
            self._setMindmapVisible(True)
        return created

    def _defaultTabView(self) -> None:
        tab = self._tab_model.getCurrentTabData()
        self.mindmap.set_scope(tab.id if tab else None)
        self._setMindmapVisible(True)

    @Slot(str)
    def openMindmapTab(self, tab_id: str) -> None:
        if self._tab_model is None:
            return
        for index, tab in enumerate(self._tab_model.getAllTabs()):
            if tab.id == tab_id:
                self._pushNavigationSnapshot(self._currentNavigationSnapshot())
                self.switchTab(index)
                return

    @Slot(str)
    def openNodeParent(self, node_id):
        context = self.mindmap.parentContext(node_id)
        if not context:
            return
        self._pushNavigationSnapshot(self._currentNavigationSnapshot())
        parent_id = context['parentId']
        tab_id = self.mindmap.links.get(parent_id)
        if tab_id and self._tab_model is not None:
            self.switchTab(self._tab_model.goalIndex(tab_id))
        else:
            self.showMindmap()
            if parent_id != self.mindmap.map.root.id:
                self.mindmap.setActivityFilter('plan:' + parent_id)
        parent = self.mindmap.map.find(parent_id)
        parent.folded = False
        self.mindmap.setPriorityFilter(1.0)
        self.mindmap.select(context['nodeId'])
        self.mindmap.sceneChanged.emit()
        self.mindmap.changed.emit()
        self.mindmap.revealNode.emit(context['nodeId'])

    @Property(bool, notify=canGoBackChanged)
    def canGoBack(self) -> bool:
        """Return whether drill-navigation history is available."""
        return bool(self._navigation_back_stack)

    def _emitCanGoBackChanged(self, was_enabled: bool) -> None:
        if was_enabled != bool(self._navigation_back_stack):
            self.canGoBackChanged.emit()

    def _currentNavigationSnapshot(self) -> NavigationSnapshot:
        tab_index = self._tab_model.currentTabIndex if self._tab_model is not None else 0
        task_index = -1
        current_task_index = getattr(self._diagram_model, "currentTaskIndex", -1)
        if isinstance(current_task_index, int) and current_task_index >= 0:
            task_index = current_task_index
        return NavigationSnapshot(tab_index=tab_index, task_index=task_index,
                                  view_kind=("tab_mindmap" if self.mindmap.tabScoped else "mindmap")
                                  if self._mindmap_visible else "diagram",
                                  date_filter=self.mindmap.dateFilter,
                                  activity_filter=self.mindmap.activityFilter,
                                  selected_node=self.mindmap.selectedId)

    def _pushNavigationSnapshot(self, snapshot: NavigationSnapshot) -> None:
        if self._restoring_navigation:
            return
        if self._navigation_back_stack and self._navigation_back_stack[-1] == snapshot:
            return
        was_enabled = bool(self._navigation_back_stack)
        self._navigation_back_stack.append(snapshot)
        self._emitCanGoBackChanged(was_enabled)

    def _clearNavigationHistory(self, *args) -> None:
        was_enabled = bool(self._navigation_back_stack)
        if not was_enabled:
            return
        self._navigation_back_stack.clear()
        self._emitCanGoBackChanged(was_enabled)

    def _shouldCaptureNavigation(self, destination_tab_index: int, destination_task_index: int = -1) -> bool:
        if self._tab_model is not None:
            if destination_tab_index < 0 or destination_tab_index >= self._tab_model.tabCount:
                return False
        current_snapshot = self._currentNavigationSnapshot()
        return (
            current_snapshot.tab_index != destination_tab_index
            or current_snapshot.task_index != destination_task_index
        )

    def _restoreNavigationSnapshot(self, snapshot: NavigationSnapshot) -> None:
        if snapshot.view_kind == "mindmap":
            if self._tab_model is not None and 0 <= snapshot.tab_index < self._tab_model.tabCount:
                self.switchTab(snapshot.tab_index)
            self.showMindmap()
            return
        if snapshot.view_kind == "kanban":
            self.kanbanBoardRequested.emit()
            return

        if self._tab_model is not None:
            if snapshot.tab_index < 0 or snapshot.tab_index >= self._tab_model.tabCount:
                return
            self.switchTab(snapshot.tab_index)
            if snapshot.view_kind == "tab_mindmap":
                self.showTabMindmap()
                return
            self.showTabCanvas()

        focus_task = getattr(self._diagram_model, "focusTask", None)
        if (
            snapshot.task_index >= 0
            and callable(focus_task)
            and snapshot.task_index < self._task_model.rowCount()
        ):
            focus_task(snapshot.task_index)

    def _tabDisplayName(self, tab_index: int) -> str:
        """Return a stable human-readable name for a tab index."""
        if self._tab_model is None:
            return "Main"
        tabs = self._tab_model.getAllTabs()
        if 0 <= tab_index < len(tabs):
            name = str(getattr(tabs[tab_index], "name", "")).strip()
            if name:
                return name
        return "Main" if tab_index == 0 else f"Goal {tab_index + 1}"

    def _publishReminderNotification(
        self,
        tab_index: int,
        reminder_title: str,
        *,
        scope_label: Optional[str] = None,
    ) -> None:
        """Send an ntfy notification for a due reminder when configured."""
        title = reminder_title.strip() or "Reminder"
        message = f"Reminder due: {title}"
        if scope_label:
            message += f"\nScope: {scope_label}"
        else:
            tab_name = self._tabDisplayName(tab_index)
            if tab_name:
                message += f"\nGoal: {tab_name}"
        _publish_ntfy_message_async(
            "ActionDraw Reminder",
            message,
            self.ntfyServer,
            self.ntfyTopic,
            self.ntfyToken,
        )

    def _standalone_reminder_to_dict(
        self,
        reminder: StandaloneReminder,
        reminder_index: Optional[int] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "title": reminder.title,
            "reminder_at": reminder.reminder_at,
        }
        if reminder.reminder_repeat:
            payload["reminder_repeat"] = reminder.reminder_repeat.copy()
        if reminder.reminder_send_notification:
            payload["reminder_send_notification"] = True
        if reminder_index is not None:
            payload["standaloneIndex"] = reminder_index
        return payload

    def _serialize_standalone_reminders(self) -> List[Dict[str, Any]]:
        return [self._standalone_reminder_to_dict(reminder) for reminder in self._standalone_reminders]

    def _load_standalone_reminders(self, payload: Any) -> None:
        self._standalone_reminders = []
        if not isinstance(payload, list):
            return
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            title = str(entry.get("title", "") or "").strip()
            if not title:
                continue
            reminder_at = entry.get("reminder_at")
            try:
                reminder_ts = float(reminder_at)
            except (TypeError, ValueError):
                continue
            self._standalone_reminders.append(
                StandaloneReminder(
                    title=title,
                    reminder_at=reminder_ts,
                    reminder_repeat=load_repeat(entry.get("reminder_repeat"), reminder_ts),
                    reminder_send_notification=bool(entry.get("reminder_send_notification", False)),
                )
            )
        self._standalone_reminders.sort(key=lambda reminder: float(reminder.reminder_at))

    def _processReminderTimers(self) -> None:
        """Process reminders for background tabs, the project, and mindmap nodes."""
        self._checkBackgroundTabReminders()
        self._checkStandaloneReminders()
        self._checkMindmapReminders()
        self._checkPlanSchedules()
        # Refresh weekday dates/counts across local midnight, even while idle.
        day = datetime.now().date()
        if getattr(self, "_plan_options_day", None) != day:
            self._plan_options_day = day
            self.mindmap.planChanged.emit()

    def _onCurrentTaskReminderTriggered(self, task_index, title, notify, reminder_at):
        tab_index = self._tab_model.currentTabIndex if self._tab_model is not None else 0
        self._emitDueReminder('task', title, notify, reminder_at,
                              tabIndex=tab_index, taskIndex=task_index, repeat=self._task_model._tasks[task_index].reminder_repeat or {})
        self._save_after_reminder()

    def _emitDueReminder(self, kind, title, notify, reminder_at=None, **source):
        """Capture conversion context before the consumed reminder is lost."""
        token = str(uuid.uuid4()) if reminder_at is not None else ''
        payload = dict(kind=kind, title=title, sendNotification=bool(notify),
                       tabIndex=-1, taskIndex=-1, nodeId='', conversionId=token,
                       scheduledDate=(datetime.fromtimestamp(reminder_at).date().isoformat()
                                      if reminder_at is not None else ''))
        payload.update(source)
        if token:
            context = dict(payload)
            if kind == 'task' and self._tab_model is not None:
                tabs = self._tab_model.getAllTabs()
                index = payload['tabIndex']
                if 0 <= index < len(tabs):
                    context['sourceTab'] = tabs[index]
                    tasks = (self._task_model.to_dict() if index == self._tab_model.currentTabIndex
                             else tabs[index].tasks).get('tasks', [])
                    row = payload['taskIndex']
                    if 0 <= row < len(tasks):
                        context['sourceTitle'] = tasks[row].get('title')
            self._due_reminders[token] = context
        self.dueReminder.emit(payload)

    @Slot(str)
    def releaseDueReminder(self, conversion_id):
        self._due_reminders.pop(conversion_id, None)

    @Slot(str, result=str)
    def convertDueReminderToGoal(self, conversion_id):
        """Convert a captured alert once, without depending on the active tab."""
        context = self._due_reminders.get(conversion_id)
        if context is None or self._tab_model is None:
            self.errorOccurred.emit('This reminder is no longer available to convert.')
            return ''
        if context.get('goalId'):
            return context['goalId']
        day = context['scheduledDate']
        goal_id = ''
        if context['kind'] == 'standalone':
            goal_id = self._tab_model.createScheduledGoal(context['title'], day, day)
        elif context['kind'] == 'mindmap':
            goal_id = self.mindmap.scheduleReminderSource(context['nodeId'], day)
        elif context['kind'] == 'task':
            tabs = self._tab_model.getAllTabs()
            source_tab = context.get('sourceTab')
            index = next((i for i, tab in enumerate(tabs) if tab is source_tab), -1)
            if index >= 0:
                # Rows have no stable IDs. Reject ambiguous/deleted/renamed sources
                # rather than promoting whichever task now occupies the old row.
                payload = (self._task_model.to_dict()
                           if index == self._tab_model.currentTabIndex else source_tab.tasks)
                matches = [i for i, task in enumerate(payload.get('tasks', []))
                           if task.get('title') == context.get('sourceTitle')]
                if len(matches) == 1:
                    model = TaskModel()
                    model._timer.stop()
                    try:
                        model.from_dict(payload)
                        target = self._findOrCreateDrillTab(matches[0], model)
                        if target >= 0:
                            goal_id = self._tab_model.getAllTabs()[target].id
                            self._tab_model.setGoalRange(goal_id, day, day)
                    finally:
                        model.deleteLater()
        if not goal_id:
            self.errorOccurred.emit('The reminder source is unavailable or ambiguous; it could not be converted.')
            return ''
        context['goalId'] = goal_id
        self._save_after_reminder()
        return goal_id

    def _onCurrentTabReminderDue(self, task_index: int, task_title: str, send_notification: bool) -> None:
        tab_index = self._tab_model.currentTabIndex if self._tab_model is not None else 0
        sent_notification = False
        if send_notification:
            self._publishReminderNotification(tab_index, task_title)
            sent_notification = True
        self.taskReminderDue.emit(tab_index, task_index, task_title, send_notification)
        if sent_notification:
            self._save_after_reminder()

    def _onCurrentTabContractBreached(
        self,
        task_index: int,
        task_title: str,
        punishment: str,
        deadline_text: str,
    ) -> None:
        tab_index = self._tab_model.currentTabIndex if self._tab_model is not None else 0
        self.taskContractBreached.emit(tab_index, task_index, task_title, punishment, deadline_text)

    def _checkBackgroundTabReminders(self) -> None:
        """Emit due reminders and contract breaches from non-active tabs."""
        if self._tab_model is None:
            return

        now = time.time()
        active_tab = self._tab_model.currentTabIndex
        needs_save = False

        for tab_index, tab in enumerate(self._tab_model.getAllTabs()):
            if tab_index == active_tab:
                continue
            tasks_payload = tab.tasks if isinstance(tab.tasks, dict) else {}
            tasks = tasks_payload.get("tasks", []) if isinstance(tasks_payload, dict) else []
            if not isinstance(tasks, list):
                continue

            tab_changed = False
            for task_index, task in enumerate(tasks):
                if not isinstance(task, dict):
                    continue
                if task.get("completed", False):
                    continue

                reminder_at = task.get("reminder_at")
                if reminder_at is None:
                    reminder_ts = None
                else:
                    try:
                        reminder_ts = float(reminder_at)
                    except (TypeError, ValueError):
                        reminder_ts = None

                if reminder_ts is not None and reminder_ts <= now:
                    rule = load_repeat(task.get("reminder_repeat"), reminder_ts)
                    send_notification = bool(task.get("reminder_send_notification", False))
                    if rule:
                        task["reminder_at"] = next_occurrence(rule, now)
                    else:
                        task.pop("reminder_at", None)
                        task.pop("reminder_send_notification", None)
                    tab_changed = True
                    title = str(task.get("title", "")).strip() or "Task"
                    if send_notification:
                        self._publishReminderNotification(tab_index, title)
                        needs_save = True
                    self.taskReminderDue.emit(tab_index, task_index, title, send_notification)
                    self._emitDueReminder('task', title, send_notification, reminder_ts,
                                          tabIndex=tab_index, taskIndex=task_index, repeat=rule or {})
                    needs_save = True

                deadline_at = task.get("contract_deadline_at")
                punishment = str(task.get("contract_punishment", "")).strip()
                if deadline_at is None or not punishment:
                    continue

                try:
                    deadline_ts = float(deadline_at)
                except (TypeError, ValueError):
                    continue

                if task.get("completed", False):
                    continue

                if deadline_ts > now:
                    continue

                if bool(task.get("contract_breached", False)) and bool(task.get("contract_breach_notified", False)):
                    continue

                task["contract_breached"] = True
                task["contract_breach_notified"] = True
                tab_changed = True

                title = str(task.get("title", "")).strip() or "Task"
                deadline_text = datetime.fromtimestamp(deadline_ts).strftime("%Y-%m-%d %H:%M")
                self.taskContractBreached.emit(tab_index, task_index, title, punishment, deadline_text)

            if tab_changed:
                model_index = self._tab_model.index(tab_index, 0)
                self._tab_model.dataChanged.emit(
                    model_index,
                    model_index,
                    [self._tab_model.CompletionRole, self._tab_model.ActiveTaskTitleRole],
                )

        if needs_save:
            self._save_after_reminder()

    @Slot(str, str, result=bool)
    def setGoalReminder(self, goal_id, reminder_at):
        node = next((key for key, value in self.mindmap.links.items() if value == goal_id), None)
        return node is not None and self.setMindmapReminder(node, reminder_at)

    @Slot(str, str, result=bool)
    @Slot(str, str, bool, result=bool)
    @Slot(str, str, bool, "QVariantMap", result=bool)
    def setMindmapReminder(self, node_id: str, reminder_at_str: str, send_notification: bool = False, repeat=None) -> bool:
        timestamp = _parse_local_datetime(reminder_at_str)
        if timestamp is None:
            return False
        try:
            rule = repeat_rule(repeat, timestamp)
        except (ValueError, TypeError):
            return False
        return self.mindmap.set_reminder(node_id, timestamp, send_notification, rule)

    @Slot(str, int, result=bool)
    def setMindmapReminderIn(self, node_id: str, minutes: int) -> bool:
        if type(minutes) is not int or not 1 <= minutes <= 2147483647:
            return False
        data = self.mindmap.reminderData(node_id)
        # Relative reminders measure elapsed time, including across DST changes.
        return self.mindmap.set_reminder(
            node_id, time.time() + minutes * 60, data['reminderSendNotification'])

    @Slot(str, int, str, result=bool)
    def setMindmapRecurringReminder(self, node_id: str, interval: int, unit: str) -> bool:
        """Start a repeating reminder one interval from now, keeping notification settings."""
        anchor = int(time.time())
        try:
            rule = repeat_rule({'interval': interval, 'unit': unit}, anchor)
            timestamp = next_occurrence(rule, anchor)
        except (ValueError, TypeError, OverflowError, OSError):
            return False
        data = self.mindmap.reminderData(node_id)
        return self.mindmap.set_reminder(
            node_id, timestamp, data['reminderSendNotification'], rule)

    @Slot(str)
    def clearMindmapReminder(self, node_id: str) -> None:
        self.mindmap.clearReminder(node_id)

    @Slot(str)
    def openMindmapReminder(self, node_id: str) -> None:
        if self.mindmap.map.find(node_id) is None:
            return
        self._saveCurrentTabState()
        self._setMindmapVisible(True)
        self.mindmap.reveal_reminder(node_id)

    @staticmethod
    def _loaded_kanban_added_at(value):
        if value is not None:
            MindMapController._validate_plan_timestamp(value)
        return value

    def _checkPlanSchedules(self) -> None:
        now = time.time()
        due = [(node_id, schedule.copy()) for node_id, schedule in self.mindmap.plan_schedules.items()
               if schedule['at'] <= now]
        delivered = False
        for node_id, schedule in due:
            node = self.mindmap.map.find(node_id)
            if node is not None and not self.mindmap._place_plan_node(node_id, 'ready'):
                continue
            self.mindmap.consume_plan_schedule(node_id)
            delivered = True
            if node is not None:
                title = node.text + ' → Kanban Ready'
                self._publishReminderNotification(0, title, scope_label="Plan")
                self.mindmapReminderDue.emit(node_id, title, True)
                self._emitDueReminder('mindmap', title, True, nodeId=node_id)
        if delivered:
            self._save_after_reminder()

    def _checkMindmapReminders(self) -> None:
        now = time.time()
        due = [(node_id, reminder.copy()) for node_id, reminder in self.mindmap.reminders.items()
               if reminder['at'] <= now]
        for node_id, reminder in due:
            node = self.mindmap.map.find(node_id)
            self.mindmap.consume_reminder(node_id, now)
            if node is None:
                continue
            if reminder['send_notification']:
                self._publishReminderNotification(0, node.text, scope_label="Mindmap")
            self.mindmapReminderDue.emit(node_id, node.text, reminder['send_notification'])
            self._emitDueReminder('mindmap', node.text, reminder['send_notification'],
                                  reminder['at'], nodeId=node_id, repeat=reminder.get('repeat') or {})
        if due:
            self._save_after_reminder()

    def _checkStandaloneReminders(self) -> None:
        """Emit due project-wide reminders and advance or clear them once handled."""
        if not self._standalone_reminders:
            return

        now = time.time()
        remaining: List[StandaloneReminder] = []
        changed = False

        for reminder in self._standalone_reminders:
            if float(reminder.reminder_at) > now:
                remaining.append(reminder)
                continue

            changed = True
            fired_at = reminder.reminder_at
            if reminder.reminder_repeat:
                reminder.reminder_at = next_occurrence(reminder.reminder_repeat, now)
                remaining.append(reminder)
            if reminder.reminder_send_notification:
                self._publishReminderNotification(0, reminder.title, scope_label="Project")
            self.standaloneReminderDue.emit(reminder.title, bool(reminder.reminder_send_notification))
            self._emitDueReminder('standalone', reminder.title, reminder.reminder_send_notification,
                                  fired_at, repeat=reminder.reminder_repeat or {})

        if not changed:
            return

        self._standalone_reminders = sorted(remaining, key=lambda r: r.reminder_at)
        self.standaloneRemindersChanged.emit()
        self._save_after_reminder()

    def _save_after_reminder(self) -> None:
        """Persist delivered occurrences and their next scheduled times."""
        if self._current_file_path:
            self.saveCurrentProject()

    def _build_active_reminder_payload(
        self,
        *,
        kind: str,
        title: str,
        tab_index: int,
        tab_name: str,
        task_index: int,
        standalone_index: int,
        reminder_ts: float,
        send_notification: bool,
        is_current_tab: bool,
        now: float,
        repeat=None,
    ) -> Dict[str, Any]:
        seconds_remaining = max(0, int(math.floor(reminder_ts - now)))
        return {
            "kind": kind,
            "repeat": repeat or {},
            "repeatText": repeat_text(repeat),
            "title": title,
            "taskTitle": title,
            "tabIndex": tab_index,
            "tabName": tab_name,
            "taskIndex": task_index,
            "standaloneIndex": standalone_index,
            "reminderAt": reminder_ts,
            "reminderText": datetime.fromtimestamp(reminder_ts).strftime("%Y-%m-%d %H:%M"),
            "secondsRemaining": seconds_remaining,
            "countdownText": _format_short_countdown(seconds_remaining),
            "sendNotification": bool(send_notification),
            "isCurrentTab": is_current_tab,
        }

    def _get_cross_tab_tasks(self, tab_index: int) -> Optional[List[Dict[str, Any]]]:
        """Return mutable task dictionaries for a tab, if available."""
        if self._tab_model is None:
            if tab_index != 0:
                return None
            payload = self._task_model.to_dict()
        else:
            if tab_index < 0 or tab_index >= self._tab_model.tabCount:
                return None
            if tab_index == self._tab_model.currentTabIndex:
                payload = self._task_model.to_dict()
            else:
                tab = self._tab_model.getAllTabs()[tab_index]
                payload = tab.tasks if isinstance(tab.tasks, dict) else {}

        if not isinstance(payload, dict):
            return None
        tasks = payload.get("tasks", [])
        if not isinstance(tasks, list):
            return None
        return tasks

    def _emit_tab_summary_changed(self, tab_index: int) -> None:
        """Notify listeners that summary data for a tab may have changed."""
        if self._tab_model is None:
            return
        model_index = self._tab_model.index(tab_index, 0)
        self._tab_model.dataChanged.emit(
            model_index,
            model_index,
            [self._tab_model.CompletionRole, self._tab_model.ActiveTaskTitleRole],
        )

    @staticmethod
    def _calendar_task_signature(tasks):
        # Ignore ticking timers, but reject stale row indices after structural edits.
        payload = [(t.get("title"), t.get("reminder_at"),
                    t.get("indent_level", 0), t.get("parent_index", -1)) for t in tasks]
        return hashlib.sha256(json.dumps(payload).encode()).hexdigest()

    @Slot("QVariantMap", str, result=bool)
    def moveCalendarReminder(self, entry, day):
        """Move a live agenda reminder to a date, preserving its local time."""
        try:
            target = date.fromisoformat(day)
            if target.isoformat() != day:
                return False
        except (TypeError, ValueError):
            return False
        kind = entry.get("kind")
        def matches(current):
            if current["kind"] != kind or current["reminderAt"] != entry.get("reminderAt"):
                return False
            if kind in ("mindmap", "kanban_schedule"):
                return current.get("nodeId") == entry.get("nodeId")
            if kind == "standalone":
                return current.get("deletionToken") == entry.get("deletionToken")
            return (kind == "task" and current.get("tabId") == entry.get("tabId")
                    and current["taskIndex"] == entry.get("taskIndex")
                    and current.get("deletionToken") == entry.get("deletionToken"))
        current = next((item for item in self.getActiveReminders() if matches(item)), None)
        if current is None:
            return False
        old = datetime.fromtimestamp(current["reminderAt"])
        moved = datetime.combine(target, old.time())
        if moved.timestamp() <= time.time():
            return False
        if old.date() == target:
            return True
        text = moved.strftime("%Y-%m-%d %H:%M:%S")
        notify = current["sendNotification"]
        if kind == "task":
            return self.setReminder(current["tabIndex"], current["taskIndex"], text, notify, current.get("repeat", {}))
        if kind == "standalone":
            return self.updateStandaloneReminder(current["standaloneIndex"], current["title"], text, notify, current.get("repeat", {}))
        if kind == "mindmap":
            return self.setMindmapReminder(current["nodeId"], text, notify, current.get("repeat", {}))
        node_id = current["nodeId"]
        def mutate():
            self.mindmap.plan_schedules[node_id] = {'at': moved.timestamp()}
            previous = self.mindmap.plan_ranges.get(node_id)
            if previous:
                delta = target - old.date()
                self.mindmap.plan_ranges[node_id] = {
                    key: (date.fromisoformat(previous[key]) + delta).isoformat()
                    for key in ('startDate', 'endDate')}
            else:
                self.mindmap.plan_ranges[node_id] = {'startDate': day, 'endDate': day}
        return self.mindmap._commit(mutate)

    @Slot("QVariantMap", result=bool)
    def deleteCalendarItem(self, entry):
        """Delete the source of an agenda row, never just its calendar schedule."""
        kind = entry.get("kind")
        if kind == "goal":
            goal_id = entry.get("id", "")
            if goal_id.startswith("plan:"):
                return self.mindmap.deleteNode(goal_id[5:])
            index = self._tab_model.goalIndex(goal_id) if self._tab_model else -1
            if index < 0:
                return False
            node_id = next((key for key, value in self.mindmap.links.items()
                            if value == goal_id), None)
            if node_id is not None:
                return self.mindmap.deleteNode(node_id)
            self.removeTab(index)
            return True
        if kind in ("mindmap", "kanban_schedule"):
            return self.mindmap.deleteNode(entry.get("nodeId", ""))
        if kind == "standalone":
            token = entry.get("deletionToken")
            index = next((i for i, item in enumerate(self._standalone_reminders)
                          if str(id(item)) == token), -1)
            if index < 0:
                return False
            self.clearStandaloneReminder(index)
            return True
        if kind != "task":
            return False
        tab_id = entry.get("tabId", "")
        index = self._tab_model.goalIndex(tab_id) if self._tab_model else 0
        tasks = self._get_cross_tab_tasks(index)
        row = entry.get("taskIndex", -1)
        if (tasks is None or not isinstance(row, int) or not 0 <= row < len(tasks)
                or entry.get("deletionToken") != self._calendar_task_signature(tasks)):
            return False
        current = self._tab_model is None or index == self._tab_model.currentTabIndex
        tab = self._tab_model.getAllTabs()[index] if self._tab_model else None
        diagram = copy.deepcopy(self._diagram_model.to_dict() if current else tab.diagram)
        tasks = copy.deepcopy(tasks)
        end = row + 1
        while end < len(tasks) and tasks[end].get("indent_level", 0) > tasks[row].get("indent_level", 0):
            end += 1

        def remap(value):
            if row <= value < end:
                return -1
            return value - (end - row) if value >= end else value

        del tasks[row:end]
        for task in tasks:
            task["parent_index"] = remap(task.get("parent_index", -1))
        removed = {item["id"] for item in diagram.get("items", [])
                   if row <= item.get("task_index", -1) < end}
        diagram["items"] = [item for item in diagram.get("items", []) if item["id"] not in removed]
        for item in diagram["items"]:
            item["task_index"] = remap(item.get("task_index", -1))
        diagram["edges"] = [edge for edge in diagram.get("edges", [])
                            if edge["from_id"] not in removed and edge["to_id"] not in removed]
        diagram["current_task_index"] = remap(diagram.get("current_task_index", -1))
        if current:
            self._task_model.from_dict({"tasks": tasks})
            self._diagram_model.from_dict(diagram)
            self._saveCurrentTabState()
        else:
            tab.tasks, tab.diagram = {"tasks": tasks}, diagram
        self._emit_tab_summary_changed(index)
        return True

    @Slot(result="QVariantList")
    def getActiveStandaloneReminders(self) -> List[Dict[str, Any]]:
        """Return active project-wide standalone reminders sorted by soonest first."""
        now = time.time()
        reminders: List[Dict[str, Any]] = []
        for reminder_index, reminder in enumerate(self._standalone_reminders):
            reminder_ts = float(reminder.reminder_at)
            if reminder_ts <= now:
                continue
            reminders.append(
                self._build_active_reminder_payload(
                    repeat=reminder.reminder_repeat,
                    kind="standalone",
                    title=reminder.title,
                    tab_index=-1,
                    tab_name="Project",
                    task_index=-1,
                    standalone_index=reminder_index,
                    reminder_ts=reminder_ts,
                    send_notification=bool(reminder.reminder_send_notification),
                    is_current_tab=False,
                    now=now,
                )
            )

        for entry in reminders:
            entry["deletionToken"] = str(id(self._standalone_reminders[entry["standaloneIndex"]]))

        reminders.sort(key=lambda entry: float(entry.get("reminderAt", 0.0)))
        return reminders

    @Slot("QVariantList", "QVariantList", str, result="QVariantMap")
    def projectCalendarReminders(self, entries, days, agenda_day):
        """Project visible dates without changing the live reminder or its action tokens."""
        counts, agenda = {}, []
        for day in set(days) | ({agenda_day} if agenda_day else set()):
            try:
                civil = date.fromisoformat(day)
                start = datetime.combine(civil, datetime.min.time()).timestamp()
                end = datetime.combine(civil + timedelta(days=1), datetime.min.time()).timestamp()
            except (TypeError, ValueError, OverflowError, OSError):
                continue
            count = 0
            for entry in entries:
                scheduled = entry['reminderAt']
                rule = entry.get('repeat')
                if rule:
                    first, total, step = occurrence_window(rule, scheduled, start, end)
                else:
                    first, total, step = scheduled, int(start <= scheduled < end), None
                count += total
                if day != agenda_day:
                    continue
                stamp = first
                for _ in range(total):
                    row = dict(entry)
                    # Source time remains intact for editing, dragging and stale-entry checks.
                    row['occurrenceAt'] = stamp
                    row['occurrenceText'] = datetime.fromtimestamp(stamp).strftime('%Y-%m-%d %H:%M')
                    row['countdownText'] = _format_short_countdown(max(0, int(stamp - time.time())))
                    agenda.append(row)
                    if step:
                        stamp += step
                    elif rule:
                        stamp = next_occurrence(rule, stamp)
            counts[day] = count
        agenda.sort(key=lambda entry: entry['occurrenceAt'])
        return {'dayCounts': counts, 'reminders': agenda if agenda_day else entries}

    @Slot(result="QVariantList")
    def getActiveReminders(self) -> List[Dict[str, Any]]:
        """Return active reminders across all tabs sorted by soonest first."""
        now = time.time()
        reminders: List[Dict[str, Any]] = []

        if self._tab_model is None:
            tab_indices = [0]
            current_tab_index = 0
        else:
            tab_indices = list(range(self._tab_model.tabCount))
            current_tab_index = self._tab_model.currentTabIndex

        for tab_index in tab_indices:
            tasks = self._get_cross_tab_tasks(tab_index)
            if tasks is None:
                continue
            if self._tab_model is None:
                tab_name = "Main"
            else:
                tab = self._tab_model.getAllTabs()[tab_index]
                tab_name = getattr(tab, "name", "") or "Goal"

            for task_index, task in enumerate(tasks):
                if not isinstance(task, dict):
                    continue
                if task.get("completed", False):
                    continue
                reminder_at = task.get("reminder_at")
                if reminder_at is None:
                    continue
                try:
                    reminder_ts = float(reminder_at)
                except (TypeError, ValueError):
                    continue
                if reminder_ts <= now:
                    continue
                title = str(task.get("title", "")).strip() or "Task"
                reminders.append(
                    self._build_active_reminder_payload(
                        repeat=task.get("reminder_repeat"),
                        kind="task",
                        title=title,
                        tab_index=tab_index,
                        tab_name=tab_name,
                        task_index=task_index,
                        standalone_index=-1,
                        reminder_ts=reminder_ts,
                        send_notification=bool(task.get("reminder_send_notification", False)),
                        is_current_tab=tab_index == current_tab_index,
                        now=now,
                    )
                )

        signatures = {}
        for entry in reminders:
            index = entry["tabIndex"]
            entry["tabId"] = self._tab_model.getAllTabs()[index].id if self._tab_model else ""
            if index not in signatures:
                signatures[index] = self._calendar_task_signature(self._get_cross_tab_tasks(index))
            entry["deletionToken"] = signatures[index]

        for node_id, reminder in self.mindmap.reminders.items():
            node = self.mindmap.map.find(node_id)
            if node is None or reminder['at'] <= now:
                continue
            entry = self._build_active_reminder_payload(
                repeat=reminder.get("repeat"),
                kind="mindmap", title=node.text, tab_index=-1, tab_name="Mindmap",
                task_index=-1, standalone_index=-1, reminder_ts=reminder['at'],
                send_notification=reminder['send_notification'], is_current_tab=False, now=now)
            entry['nodeId'] = node_id
            reminders.append(entry)
        for node_id, schedule in self.mindmap.plan_schedules.items():
            node = self.mindmap.map.find(node_id)
            if node is None:
                continue
            entry = self._build_active_reminder_payload(
                kind="kanban_schedule", title=node.text, tab_index=-1,
                tab_name="Add to Kanban → Ready", task_index=-1, standalone_index=-1,
                reminder_ts=schedule['at'], send_notification=True, is_current_tab=False, now=now)
            entry['nodeId'] = node_id
            reminders.append(entry)
        reminders.extend(self.getActiveStandaloneReminders())
        reminders.sort(key=lambda entry: float(entry.get("reminderAt", 0.0)))
        return reminders

    @Slot(result="QVariantList")
    def getActiveContracts(self) -> List[Dict[str, Any]]:
        """Return active contracts across all tabs with countdown/overdue metadata."""
        now = time.time()
        contracts: List[Dict[str, Any]] = []

        if self._tab_model is None:
            tasks = self._task_model.to_dict().get("tasks", [])
            for task_index, task in enumerate(tasks):
                if not isinstance(task, dict):
                    continue
                if task.get("completed", False):
                    continue
                deadline_at = task.get("contract_deadline_at")
                punishment = str(task.get("contract_punishment", "")).strip()
                if deadline_at is None or not punishment:
                    continue
                try:
                    deadline_ts = float(deadline_at)
                except (TypeError, ValueError):
                    continue
                title = str(task.get("title", "")).strip() or "Task"
                contracts.append(
                    {
                        "tabIndex": 0,
                        "tabName": "Main",
                        "taskIndex": task_index,
                        "taskTitle": title,
                        "deadlineText": datetime.fromtimestamp(deadline_ts).strftime("%Y-%m-%d %H:%M"),
                        "deadlineAt": deadline_ts,
                        "remainingSeconds": float(deadline_ts - now),
                        "breached": bool(task.get("contract_breached", False)) or deadline_ts <= now,
                        "punishment": punishment,
                    }
                )
            return contracts

        current_tab_index = self._tab_model.currentTabIndex
        for tab_index, tab in enumerate(self._tab_model.getAllTabs()):
            tab_tasks_payload = self._task_model.to_dict() if tab_index == current_tab_index else tab.tasks
            tasks = tab_tasks_payload.get("tasks", []) if isinstance(tab_tasks_payload, dict) else []
            if not isinstance(tasks, list):
                continue
            tab_name = getattr(tab, "name", "") or "Goal"
            for task_index, task in enumerate(tasks):
                if not isinstance(task, dict):
                    continue
                if task.get("completed", False):
                    continue
                deadline_at = task.get("contract_deadline_at")
                punishment = str(task.get("contract_punishment", "")).strip()
                if deadline_at is None or not punishment:
                    continue
                try:
                    deadline_ts = float(deadline_at)
                except (TypeError, ValueError):
                    continue
                title = str(task.get("title", "")).strip() or "Task"
                contracts.append(
                    {
                        "tabIndex": tab_index,
                        "tabName": tab_name,
                        "taskIndex": task_index,
                        "taskTitle": title,
                        "deadlineText": datetime.fromtimestamp(deadline_ts).strftime("%Y-%m-%d %H:%M"),
                        "deadlineAt": deadline_ts,
                        "remainingSeconds": float(deadline_ts - now),
                        "breached": bool(task.get("contract_breached", False)) or deadline_ts <= now,
                        "punishment": punishment,
                    }
                )

        contracts.sort(key=lambda entry: float(entry.get("deadlineAt", 0.0)))
        return contracts

    @Slot(int, int)
    def clearReminder(self, tab_index: int, task_index: int) -> None:
        """Clear a reminder in the current tab or a background tab."""
        tasks = self._get_cross_tab_tasks(tab_index)
        if tasks is None:
            return
        if task_index < 0 or task_index >= len(tasks):
            return
        task = tasks[task_index]
        if not isinstance(task, dict) or task.get("reminder_at") is None:
            return

        if self._tab_model is None or tab_index == self._tab_model.currentTabIndex:
            self._task_model.clearReminderAt(task_index)
            return

        task.pop("reminder_at", None)
        task.pop("reminder_send_notification", None)
        task.pop("reminder_repeat", None)
        self._emit_tab_summary_changed(tab_index)

    @Slot(int, int, str, result=bool)
    @Slot(int, int, str, bool, result=bool)
    @Slot(int, int, str, bool, "QVariantMap", result=bool)
    def setReminder(
        self,
        tab_index: int,
        task_index: int,
        reminder_at_str: str,
        send_notification: bool = False,
        repeat=None,
    ) -> bool:
        """Set a reminder in the current tab or a background tab."""
        tasks = self._get_cross_tab_tasks(tab_index)
        if tasks is None:
            return False
        if task_index < 0 or task_index >= len(tasks):
            return False
        task = tasks[task_index]
        if not isinstance(task, dict):
            return False

        if self._tab_model is None or tab_index == self._tab_model.currentTabIndex:
            return bool(self._task_model.setReminderAt(task_index, reminder_at_str, send_notification, repeat))

        reminder_at = _parse_local_datetime(reminder_at_str)
        if reminder_at is None:
            return False
        try:
            rule = repeat_rule(repeat, reminder_at)
        except (ValueError, TypeError):
            return False

        task["reminder_repeat"] = rule
        task["reminder_at"] = reminder_at
        if send_notification:
            task["reminder_send_notification"] = True
        else:
            task.pop("reminder_send_notification", None)
        self._emit_tab_summary_changed(tab_index)
        return True

    @Slot(str, str, result=bool)
    @Slot(str, str, bool, result=bool)
    @Slot(str, str, bool, "QVariantMap", result=bool)
    def addStandaloneReminder(
        self,
        title: str,
        reminder_at_str: str,
        send_notification: bool = False,
        repeat=None,
    ) -> bool:
        """Create a project-wide standalone reminder."""
        normalized_title = str(title or "").strip()
        if not normalized_title:
            return False

        reminder_at = _parse_local_datetime(reminder_at_str)
        if reminder_at is None:
            return False
        try:
            rule = repeat_rule(repeat, reminder_at)
        except (ValueError, TypeError):
            return False

        self._standalone_reminders.append(
            StandaloneReminder(
                title=normalized_title,
                reminder_at=reminder_at,
                reminder_repeat=rule,
                reminder_send_notification=bool(send_notification),
            )
        )
        self._standalone_reminders.sort(key=lambda reminder: float(reminder.reminder_at))
        self.standaloneRemindersChanged.emit()
        return True

    @Slot(int, str, str, result=bool)
    @Slot(int, str, str, bool, result=bool)
    @Slot(int, str, str, bool, "QVariantMap", result=bool)
    def updateStandaloneReminder(
        self,
        reminder_index: int,
        title: str,
        reminder_at_str: str,
        send_notification: bool = False,
        repeat=None,
    ) -> bool:
        """Update a project-wide standalone reminder by its current list index."""
        if reminder_index < 0 or reminder_index >= len(self._standalone_reminders):
            return False

        normalized_title = str(title or "").strip()
        if not normalized_title:
            return False

        reminder_at = _parse_local_datetime(reminder_at_str)
        if reminder_at is None:
            return False
        try:
            rule = repeat_rule(repeat, reminder_at)
        except (ValueError, TypeError):
            return False

        reminder = self._standalone_reminders[reminder_index]
        reminder.reminder_repeat = rule
        reminder.title = normalized_title
        reminder.reminder_at = reminder_at
        reminder.reminder_send_notification = bool(send_notification)
        self._standalone_reminders.sort(key=lambda item: float(item.reminder_at))
        self.standaloneRemindersChanged.emit()
        return True

    @Slot(int)
    def clearStandaloneReminder(self, reminder_index: int) -> None:
        """Clear a project-wide standalone reminder by its current list index."""
        if reminder_index < 0 or reminder_index >= len(self._standalone_reminders):
            return
        self._standalone_reminders.pop(reminder_index)
        self.standaloneRemindersChanged.emit()

    def _string_setting(self, key: str, default: str = "") -> str:
        """Read a string setting from QSettings."""
        value = self._settings.value(key, default)
        if value is None:
            return default
        return str(value)

    @Property(str, notify=ntfySettingsChanged)
    def ntfyServer(self) -> str:
        """Return the configured ntfy server, or the default server."""
        stored = self._string_setting("notifications/ntfy_server", "").strip()
        return stored or DEFAULT_NTFY_SERVER

    @Property(str, notify=ntfySettingsChanged)
    def ntfyTopic(self) -> str:
        """Return the configured ntfy topic."""
        return self._string_setting("notifications/ntfy_topic", "").strip()

    @Property(str, notify=ntfySettingsChanged)
    def ntfyToken(self) -> str:
        """Return the configured ntfy bearer token."""
        return self._string_setting("notifications/ntfy_token", "")

    @Property(bool, notify=ntfySettingsChanged)
    def ntfyConfigured(self) -> bool:
        """Return whether reminder notifications are configured."""
        return bool(self.ntfyTopic.strip())

    @Slot(str, str, str)
    def saveNtfySettings(self, server: str, topic: str, token: str) -> None:
        """Persist ntfy settings used for reminder notifications."""
        normalized_server = (server or "").strip() or DEFAULT_NTFY_SERVER
        normalized_topic = (topic or "").strip()
        normalized_token = token or ""

        changed = (
            normalized_server != self.ntfyServer
            or normalized_topic != self.ntfyTopic
            or normalized_token != self.ntfyToken
        )
        if not changed:
            return

        self._settings.setValue("notifications/ntfy_server", normalized_server)
        self._settings.setValue("notifications/ntfy_topic", normalized_topic)
        self._settings.setValue("notifications/ntfy_token", normalized_token)
        self._settings.sync()
        self.ntfySettingsChanged.emit()

    @Slot(str, str, str, result=bool)
    def sendTestNtfyNotification(self, server: str, topic: str, token: str) -> bool:
        """Publish a test ntfy notification using explicit dialog values."""
        normalized_server = (server or "").strip() or DEFAULT_NTFY_SERVER
        normalized_topic = (topic or "").strip()
        normalized_token = token or ""

        if not normalized_topic:
            self.testNotificationCompleted.emit(
                False,
                "Notifications are not configured until you set an ntfy topic",
            )
            return False

        def _report_result(success: bool, error_message: str) -> None:
            if success:
                self.testNotificationCompleted.emit(True, "Test notification sent")
            else:
                detail = error_message.strip()
                message = "Failed to send test notification"
                if detail:
                    message += f": {detail}"
                self.testNotificationCompleted.emit(False, message)

        _publish_ntfy_message_async(
            "ActionDraw Test Notification",
            "This is a test notification from ActionDraw.",
            normalized_server,
            normalized_topic,
            normalized_token,
            callback=_report_result,
        )
        return True

    def _load_recent_projects(self) -> List[str]:
        """Load recent projects list from settings."""
        stored = self._settings.value("recentProjects", [])
        # QSettings may return a string if only one item, or None
        if stored is None:
            return []
        if isinstance(stored, str):
            stored = [stored] if stored else []
        if isinstance(stored, list):
            # Filter out non-existent files
            return [p for p in stored if p and os.path.exists(p)][:self.MAX_RECENT_PROJECTS]
        return []

    def _load_project_open_counts(self) -> Dict[str, int]:
        """Read counts independently of the bounded recent-project history."""
        try:
            stored = json.loads(self._settings.value("projectOpenCounts", "{}"))
        except (TypeError, ValueError):
            return {}
        if not isinstance(stored, dict):
            return {}
        return {path: count for path, count in stored.items()
                if isinstance(path, str) and type(count) is int and count > 0}

    def _record_project_open(self, file_path: str) -> None:
        self._project_open_counts[file_path] = self._project_open_counts.get(file_path, 0) + 1
        self._settings.setValue("projectOpenCounts", json.dumps(self._project_open_counts))
        self._settings.sync()
        self.frequentProjectsChanged.emit()

    @Property("QVariantList", notify=frequentProjectsChanged)
    def frequentProjects(self) -> List[dict]:
        """Most opened existing projects, with recent opens breaking ties."""
        recency = {path: index for index, path in enumerate(self._recent_projects)}
        paths = sorted(
            (path for path in self._project_open_counts if os.path.isfile(path)),
            key=lambda path: (-self._project_open_counts[path],
                              recency.get(path, self.MAX_RECENT_PROJECTS), path),
        )
        return [{"path": path, "name": os.path.splitext(os.path.basename(path))[0],
                 "openCount": self._project_open_counts[path]}
                for path in paths[:self.MAX_RECENT_PROJECTS]]

    def _load_sidebar_expanded_setting(self) -> bool:
        """Load persisted sidebar expansion preference."""
        stored = self._settings.value("ui/sidebar_expanded", True)
        if isinstance(stored, bool):
            return stored
        if isinstance(stored, (int, float)):
            return bool(stored)
        if isinstance(stored, str):
            return stored.strip().lower() in {"1", "true", "yes", "on"}
        return True

    def _save_recent_projects(self) -> None:
        """Save recent projects list to settings."""
        self._settings.setValue("recentProjects", self._recent_projects)
        self._settings.sync()  # Ensure settings are written to disk

    def _add_to_recent(self, file_path: str) -> None:
        """Add a project to the recent projects list."""
        if not file_path or not os.path.exists(file_path):
            return
        # Remove if already in list
        if file_path in self._recent_projects:
            self._recent_projects.remove(file_path)
        # Add to front
        self._recent_projects.insert(0, file_path)
        # Trim to max size
        self._recent_projects = self._recent_projects[:self.MAX_RECENT_PROJECTS]
        self._save_recent_projects()
        self.recentProjectsChanged.emit()

    @Property("QVariantList", notify=recentProjectsChanged)
    def recentProjects(self) -> List[str]:
        """Return the list of recent project file paths."""
        return self._recent_projects

    @Property(bool, notify=sidebarExpandedChanged)
    def sidebarExpanded(self) -> bool:
        """Return whether the tab sidebar should be expanded."""
        return self._sidebar_expanded

    @Slot(bool)
    def setSidebarExpanded(self, expanded: bool) -> None:
        """Persist and broadcast tab sidebar expansion state."""
        expanded_flag = bool(expanded)
        if self._sidebar_expanded == expanded_flag:
            return
        self._sidebar_expanded = expanded_flag
        self._settings.setValue("ui/sidebar_expanded", self._sidebar_expanded)
        self._settings.sync()
        self.sidebarExpandedChanged.emit()

    @Slot()
    def newInstanceActionDraw(self) -> None:
        """Open a new instance of ActionDraw."""
        script_dir = os.path.dirname(os.path.abspath(__file__))
        actiondraw_path = os.path.join(script_dir, "actiondraw.py")
        self._launchScript(actiondraw_path)

    def _launchScript(self, script_path: str) -> None:
        """Launch a Python script as a new process."""
        try:
            subprocess.Popen(
                [sys.executable, os.path.abspath(script_path)],
                start_new_session=True,
            )
        except OSError as e:
            self.errorOccurred.emit(f"Failed to open new instance: {e}")

    @Slot(result=list)
    def getRecentProjectNames(self) -> List[Dict[str, str]]:
        """Return list of recent projects with display name and path."""
        result = []
        for path in self._recent_projects:
            name = os.path.basename(path)
            # Remove .progress extension for display
            if name.endswith(".progress"):
                name = name[:-9]
            result.append({"name": name, "path": path})
        return result

    @Property(str, notify=currentFilePathChanged)
    def currentFilePath(self) -> str:
        """Return the current project file path."""
        return self._current_file_path

    @Property("QVariantList", notify=workspaceMarkdownTabsChanged)
    def workspaceMarkdownTabs(self) -> List[Dict[str, str]]:
        """Return the project-level ActionDraw markdown tabs."""
        return normalize_editor_tabs(self._workspace_markdown_tabs, fallback_text="")

    @Slot(result="QVariantList")
    def getWorkspaceMarkdownTabs(self) -> List[Dict[str, str]]:
        """Return normalized project-level markdown tabs."""
        return self.workspaceMarkdownTabs

    @Slot("QVariantList")
    def setWorkspaceMarkdownTabs(self, tabs: List[Dict[str, str]]) -> None:
        """Persist normalized project-level markdown tabs in memory."""
        normalized_tabs = normalize_editor_tabs(tabs, fallback_text="")
        if normalized_tabs == self._workspace_markdown_tabs:
            return
        self._workspace_markdown_tabs = normalized_tabs
        self.workspaceMarkdownTabsChanged.emit()

    @Slot(result="QVariantList")
    def getCurrentTabMarkdownTabs(self) -> List[Dict[str, str]]:
        """Return normalized markdown tabs for the active project tab."""
        if self._tab_model is None or self._tab_model.tabCount <= 0:
            return normalize_editor_tabs([], fallback_text="")
        current_index = self._tab_model.currentTabIndex
        tabs = self._tab_model.getAllTabs()
        if current_index < 0 or current_index >= len(tabs):
            return normalize_editor_tabs([], fallback_text="")
        return normalize_editor_tabs(getattr(tabs[current_index], "markdown_tabs", []), fallback_text="")

    @Slot("QVariantList")
    def setCurrentTabMarkdownTabs(self, tabs: List[Dict[str, str]]) -> None:
        """Persist normalized markdown tabs for the active project tab."""
        if self._tab_model is None or self._tab_model.tabCount <= 0:
            return
        current_index = self._tab_model.currentTabIndex
        all_tabs = self._tab_model.getAllTabs()
        if current_index < 0 or current_index >= len(all_tabs):
            return
        normalized_tabs = normalize_editor_tabs(tabs, fallback_text="")
        current_tab = all_tabs[current_index]
        if normalized_tabs == current_tab.markdown_tabs:
            return
        current_tab.markdown_tabs = normalized_tabs
        self.currentTabMarkdownTabsChanged.emit()

    @Slot(str, float, float, result=str)
    def createTaskFromWorkspaceMarkdownSelection(self, selected_text: str, x: float, y: float) -> str:
        """Create a top-level task from selected workspace markdown text."""
        text = str(selected_text or "").strip()
        if not text or (self._tab_model is not None and self._tab_model.currentTabIndex < 0):
            return ""
        add_task_from_text = getattr(self._diagram_model, "addTaskFromText", None)
        if not callable(add_task_from_text):
            return ""
        return str(add_task_from_text(text, float(x), float(y)) or "")

    @Slot(str, float, float, result="QVariantList")
    def createTasksFromWorkspaceMarkdownList(
        self,
        selected_text: str,
        x: float,
        y: float,
    ) -> List[str]:
        """Create a task chain from workspace or tab Markdown."""
        if self._tab_model is not None and self._tab_model.currentTabIndex < 0:
            return []
        create_tasks = getattr(self._diagram_model, "createTasksFromMarkdownListAtPosition", None)
        if not callable(create_tasks):
            return []
        return list(create_tasks(selected_text, float(x), float(y)) or [])

    @Slot(str, result=int)
    def createTabFromMarkdownSelection(self, selected_text: str) -> int:
        """Create and switch to a project tab from selected markdown text."""
        if self._tab_model is None:
            return -1

        tab_name = str(selected_text or "").strip()
        if not tab_name:
            return -1

        self._saveCurrentTabState()
        self._tab_model.addTab(tab_name)
        created_index = self._tab_model.tabCount - 1
        self.switchTab(created_index)
        return created_index

    @Slot(result=int)
    def createTabsFromClipboard(self) -> int:
        """Create project tabs from non-empty clipboard lines without switching tabs."""
        if self._tab_model is None:
            return 0

        from PySide6.QtGui import QGuiApplication

        clipboard = QGuiApplication.clipboard()
        if clipboard is None:
            return 0

        created_count = 0
        for tab in parse_tabs_from_clipboard_text(clipboard.text()):
            tab_name = str(tab.get("name", "") or "").strip()
            if not tab_name:
                continue
            self._tab_model.addTab(tab_name)
            created_count += 1
        return created_count

    def _normalize_file_path(self, file_path: str) -> str:
        """Convert file URLs into local paths, including Windows file URLs."""
        if file_path.startswith("file:"):
            url = QUrl(file_path)
            if url.isLocalFile():
                file_path = url.toLocalFile()
            else:
                file_path = url.path()
        if os.name == "nt" and file_path.startswith("/") and len(file_path) > 2 and file_path[2] == ":":
            file_path = file_path[1:]
        return file_path

    @Slot(result=bool)
    def hasCurrentFile(self) -> bool:
        """Return True if a current project file is set."""
        return bool(self._current_file_path)

    def _build_project_data(self) -> Dict[str, Any]:
        """Build a normalized project payload from live in-memory state."""
        if self._tab_model is not None:
            tabs_data = []
            current_tab_index = self._tab_model.currentTabIndex
            current_tasks = self._task_model.to_dict()
            current_diagram = self._diagram_model.to_dict()
            for index, tab in enumerate(self._tab_model.getAllTabs()):
                tabs_data.append({
                    "id": tab.id,
                    "name": tab.name,
                    "tasks": current_tasks if index == current_tab_index else tab.tasks,
                    "diagram": current_diagram if index == current_tab_index else tab.diagram,
                    "action_paint": copy.deepcopy(getattr(tab, "action_paint", {})),
                    "markdown_tabs": normalize_editor_tabs(tab.markdown_tabs, fallback_text=""),
                    "priority": tab.priority,
                    "priority_time_hours": tab.priority_time_hours,
                    "priority_subjective_value": tab.priority_subjective_value,
                    "priority_score": tab.priority_score,
                    "include_in_priority_plot": tab.include_in_priority_plot,
                    "icon": tab.icon,
                    "color": tab.color,
                    "pinned": tab.pinned,
                    "goals": tab.goals,
                    "goal_start_date": tab.goal_start_date,
                    "goal_end_date": tab.goal_end_date,
                    "assessment": TabModel._normalizeAssessment(tab.assessment),
                    "kanban_status": tab.kanban_status,
                    "kanban_slot_hour": tab.kanban_slot_hour,
                    "kanban_duration_hours": tab.kanban_duration_hours,
                    "kanban_added_at": tab.kanban_added_at,
                })

            return {
                "version": self.PROJECT_VERSION,
                "tabs": tabs_data,
                "active_tab": current_tab_index,
                "priority_scoring": {"value_weight": self._tab_model.priorityValueWeight,
                                     "time_weight": self._tab_model.priorityTimeWeight},
                "workspace_markdown_tabs": normalize_editor_tabs(self._workspace_markdown_tabs, fallback_text=""),
                "mindmap": self.mindmap.to_dict(),
                "standalone_reminders": self._serialize_standalone_reminders(),
                "day_priorities": self._day_priorities.to_dict(),
            }

        return {
            "version": self.PROJECT_VERSION,
            "tabs": [{
                "name": "Main",
                "tasks": self._task_model.to_dict(),
                "diagram": self._diagram_model.to_dict(),
                "action_paint": {"elements": [], "actions": [], "last_imported_signature": ""},
            }],
            "active_tab": 0,
            "workspace_markdown_tabs": normalize_editor_tabs(self._workspace_markdown_tabs, fallback_text=""),
            "mindmap": self.mindmap.to_dict(),
            "standalone_reminders": self._serialize_standalone_reminders(),
            "day_priorities": self._day_priorities.to_dict(),
        }

    def _serialize_project_payload(self, project_data: Dict[str, Any]) -> str:
        """Return deterministic JSON text for change detection."""
        normalized = self._normalize_project_payload_for_change_detection(project_data)
        return json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def _normalize_project_payload_for_change_detection(self, project_data: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize runtime-only fields so background timers do not mark projects as dirty."""
        normalized = copy.deepcopy(project_data)
        tabs = normalized.get("tabs")
        if not isinstance(tabs, list):
            return normalized

        for tab in tabs:
            if not isinstance(tab, dict):
                continue
            tasks_payload = tab.get("tasks")
            if not isinstance(tasks_payload, dict):
                continue
            tasks = tasks_payload.get("tasks")
            if not isinstance(tasks, list):
                continue
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                if not bool(task.get("completed", False)):
                    task.pop("time_spent", None)

        return normalized

    @Slot(result=bool)
    def hasUnsavedChanges(self) -> bool:
        """Return True when current in-memory state differs from last save/load snapshot."""
        current_snapshot = self._serialize_project_payload(self._build_project_data())
        return current_snapshot != self._last_saved_snapshot

    @Slot(result=bool)
    def saveCurrentProject(self) -> bool:
        """Save the current project to the existing file path."""
        if not self._current_file_path:
            self.errorOccurred.emit("No current project file selected")
            return False
        return self.saveProject(self._current_file_path, force_prompt=False)

    @Slot(str, result=bool)
    def saveProjectAs(self, file_path: str) -> bool:
        """Save project under a new path and always prompt for encryption choice."""
        return self.saveProject(file_path, force_prompt=True)

    def _saveCurrentTabState(self) -> None:
        """Save the current task/diagram state to the tab model."""
        if self._tab_model is not None:
            self._tab_model.setCurrentTabData(
                self._task_model.to_dict(),
                self._diagram_model.to_dict()
            )

    def _refreshCurrentTabTasks(self, *args) -> None:
        if self._tab_model is not None and not self._task_model._loading:
            self._tab_model.updateCurrentTabTasks(self._task_model.to_dict())

    def _refreshCurrentTabDiagram(self) -> None:
        """Update the current tab's diagram data (including active task)."""
        if self._tab_model is not None:
            self._tab_model.setCurrentTabData(
                self._task_model.to_dict(),
                self._diagram_model.to_dict()
            )

    def _begin_yubikey_interaction(self, operation: str) -> None:
        if operation == "load":
            message = "Touch your YubiKey to decrypt this project."
        else:
            message = "Touch your YubiKey to encrypt and save this project."
        self.yubiKeyInteractionStarted.emit(message)
        QCoreApplication.processEvents()

    def _end_yubikey_interaction(self) -> None:
        self.yubiKeyInteractionFinished.emit()
        QCoreApplication.processEvents()

    def _prompt_encryption_credentials(
        self,
        operation: str,
        file_path: str,
        envelope: Optional[Dict[str, Any]] = None,
    ) -> Optional[EncryptionCredentials]:
        """Prompt the user for credentials on each encrypted save/load operation."""
        from PySide6.QtWidgets import QInputDialog, QLineEdit

        save_mode = operation == "save"
        title = "Save Encrypted Project" if save_mode else "Load Encrypted Project"

        if save_mode:
            modes = ["Passphrase only", "YubiKey only", "Passphrase + YubiKey"]
            mode, ok = QInputDialog.getItem(
                None,
                title,
                "Select encryption mode:",
                modes,
                0,
                False,
            )
            if not ok:
                return None
            require_passphrase = mode in ("Passphrase only", "Passphrase + YubiKey")
            require_yubikey = mode in ("YubiKey only", "Passphrase + YubiKey")
            slot_default = "2"
        else:
            if not isinstance(envelope, dict):
                self.errorOccurred.emit("Encrypted project metadata is missing")
                return None
            encryption = envelope.get("encryption")
            if not isinstance(encryption, dict):
                self.errorOccurred.emit("Encrypted project metadata is invalid")
                return None
            auth_mode = str(encryption.get("auth_mode", "")).strip()
            require_passphrase = auth_mode in ("passphrase", "passphrase+yubikey")
            require_yubikey = auth_mode in ("yubikey", "passphrase+yubikey")
            yk_meta = encryption.get("yubikey")
            slot_default = "2"
            if isinstance(yk_meta, dict):
                slot_default = str(yk_meta.get("slot", "2"))

        if require_yubikey and not has_yubikey_cli():
            self.errorOccurred.emit(yubikey_support_guidance())
            return None

        passphrase: Optional[str] = None
        if require_passphrase:
            if save_mode:
                entered = self._prompt_save_passphrase_with_confirmation(
                    title=title,
                    include_yubikey_note=require_yubikey,
                )
                if entered is None:
                    return None
                passphrase = entered
            else:
                prompt = "Enter passphrase:"
                entered, ok = QInputDialog.getText(None, title, prompt, QLineEdit.Password)
                if not ok:
                    return None
                if not entered:
                    self.errorOccurred.emit("Passphrase cannot be empty")
                    return None
                passphrase = entered

        slot = "2"
        if require_yubikey:
            choices = ["1", "2"]
            index = 1 if slot_default not in choices else choices.index(slot_default)
            selected_slot, ok = QInputDialog.getItem(
                None,
                title,
                "Select YubiKey slot:",
                choices,
                index,
                False,
            )
            if not ok:
                return None
            slot = selected_slot

        return EncryptionCredentials(
            passphrase=passphrase,
            use_yubikey=require_yubikey,
            yubikey_slot=slot,
        )

    def _prompt_save_passphrase_with_confirmation(
        self,
        *,
        title: str,
        include_yubikey_note: bool,
    ) -> Optional[str]:
        """Prompt for passphrase and confirmation with live crack-time estimate."""
        from PySide6.QtWidgets import (
            QDialog,
            QDialogButtonBox,
            QFormLayout,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPlainTextEdit,
            QPushButton,
            QSizePolicy,
            QSpinBox,
            QVBoxLayout,
        )
        from PySide6.QtGui import QGuiApplication
        from eff_diceware import generate_passphrase

        dialog = QDialog()
        dialog.setWindowTitle(title)
        dialog.setModal(True)
        dialog.setMinimumWidth(680)
        dialog.resize(680, 420)

        layout = QVBoxLayout(dialog)
        layout.setSpacing(10)

        intro = QLabel(
            "Enter your passphrase twice. The estimate below is based on offline attacks "
            "against Argon2id-derived key material."
        )
        intro.setWordWrap(True)
        intro.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        layout.addWidget(intro)

        form = QFormLayout()
        passphrase_edit = QLineEdit()
        passphrase_edit.setObjectName("savePassphraseEdit")
        passphrase_edit.setEchoMode(QLineEdit.Password)
        confirm_edit = QLineEdit()
        confirm_edit.setObjectName("confirmPassphraseEdit")
        confirm_edit.setEchoMode(QLineEdit.Password)
        form.addRow("Passphrase:", passphrase_edit)
        form.addRow("Confirm passphrase:", confirm_edit)
        layout.addLayout(form)

        gen_row = QHBoxLayout()
        gen_button = QPushButton("Suggest passphrase (EFF diceware)")
        gen_button.setObjectName("generatePassphraseButton")
        word_count_spin = QSpinBox()
        word_count_spin.setObjectName("wordCountSpinBox")
        word_count_spin.setRange(4, 12)
        word_count_spin.setValue(6)
        word_count_spin.setPrefix("Words: ")
        gen_row.addWidget(gen_button)
        gen_row.addWidget(word_count_spin)
        gen_row.addStretch()
        layout.addLayout(gen_row)

        def _generate_and_fill() -> None:
            passphrase, _bits = generate_passphrase(
                num_words=word_count_spin.value(), separator="-"
            )
            passphrase_edit.setText(passphrase)
            confirm_edit.setText(passphrase)
            passphrase_edit.setEchoMode(QLineEdit.Normal)
            confirm_edit.setEchoMode(QLineEdit.Normal)

        gen_button.clicked.connect(_generate_and_fill)

        status_label = QLabel("Passphrase cannot be empty.")
        status_label.setObjectName("passphraseStatusLabel")
        status_label.setStyleSheet("color: #d67f4b;")
        status_label.setWordWrap(True)
        status_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        layout.addWidget(status_label)

        estimate_label = QPlainTextEdit()
        estimate_label.setObjectName("passphraseEstimateLabel")
        estimate_label.setReadOnly(True)
        estimate_label.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        estimate_label.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        estimate_label.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        estimate_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        estimate_label.setMinimumHeight(150)
        estimate_label.setMaximumHeight(340)
        estimate_label.setPlainText("Enter a passphrase to see a crack-time estimate.")
        layout.addWidget(estimate_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setObjectName("savePassphraseOkButton")
        buttons.button(QDialogButtonBox.Cancel).setObjectName("savePassphraseCancelButton")
        layout.addWidget(buttons)

        min_height = 380
        max_height = 900
        screen = dialog.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            max_height = int(screen.availableGeometry().height() * 0.9)

        def _fit_dialog_height() -> None:
            layout.activate()
            target_height = max(min_height, layout.sizeHint().height() + 24)
            target_height = min(target_height, max_height)
            if dialog.height() != target_height:
                dialog.resize(dialog.width(), target_height)

        def _refresh() -> None:
            passphrase = passphrase_edit.text()
            confirmation = confirm_edit.text()
            valid, message = _validate_passphrase_confirmation(passphrase, confirmation)
            status_label.setText(message)
            status_label.setStyleSheet("color: #6dc37b;" if valid else "color: #d67f4b;")
            buttons.button(QDialogButtonBox.Ok).setEnabled(valid)
            estimate_label.setPlainText(
                _build_passphrase_crack_time_report(
                    passphrase,
                    include_yubikey_note=include_yubikey_note,
                )
            )
            _fit_dialog_height()

        passphrase_edit.textChanged.connect(_refresh)
        confirm_edit.textChanged.connect(_refresh)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)

        _refresh()
        if dialog.exec() != QDialog.Accepted:
            return None
        return passphrase_edit.text()

    @Slot(result=bool)
    def hasYubiKeySupport(self) -> bool:
        """Return True when YubiKey CLI support is currently available."""
        return has_yubikey_cli()

    @Slot(result=str)
    def getYubiKeySupportGuidance(self) -> str:
        """Return setup guidance for enabling YubiKey support on this OS."""
        return yubikey_support_guidance()

    @Slot(str, result=bool)
    def saveProject(self, file_path: str, force_prompt: bool = True) -> bool:
        """Save the current project to a JSON file in v1.1 format.

        Args:
            file_path: Path to save the project file (should end in .progress)
            force_prompt: True to force prompting for encryption choice/credentials.
        """
        file_path = self._normalize_file_path(file_path)

        if not file_path:
            self.errorOccurred.emit("No file path specified")
            return False

        # Ensure .progress extension
        if not file_path.endswith(".progress"):
            file_path += ".progress"

        if file_path != self._current_file_path:
            self.projectAccessEnding.emit()

        try:
            # Save current tab state first
            self._saveCurrentTabState()
            payload_data = self._build_project_data()
            project_data = dict(payload_data)
            project_data["saved_at"] = datetime.now().isoformat()

            if (
                not force_prompt
                and self._cached_key_material is not None
                and self._cached_encryption_file_path == file_path
            ):
                encrypted_payload = encrypt_with_derived_key(project_data, self._cached_key_material)
                encrypted_payload["version"] = self.ENCRYPTED_PROJECT_VERSION
            else:
                credentials: Optional[EncryptionCredentials]
                if (
                    not force_prompt
                    and self._cached_encryption_credentials is not None
                    and self._cached_encryption_file_path == file_path
                ):
                    credentials = EncryptionCredentials(
                        passphrase=self._cached_encryption_credentials.passphrase,
                        use_yubikey=self._cached_encryption_credentials.use_yubikey,
                        yubikey_slot=self._cached_encryption_credentials.yubikey_slot,
                    )
                else:
                    credentials = self._prompt_encryption_credentials("save", file_path)
                if credentials is None:
                    return False

                if credentials.use_yubikey:
                    self._begin_yubikey_interaction("save")
                try:
                    key_material = derive_key_material(credentials)
                    encrypted_payload = encrypt_with_derived_key(project_data, key_material)
                    encrypted_payload["version"] = self.ENCRYPTED_PROJECT_VERSION
                finally:
                    if credentials.use_yubikey:
                        self._end_yubikey_interaction()

                self._cached_key_material = key_material
                self._cached_encryption_credentials = EncryptionCredentials(
                    passphrase=credentials.passphrase,
                    use_yubikey=credentials.use_yubikey,
                    yubikey_slot=credentials.yubikey_slot,
                )
                self._cached_encryption_file_path = file_path

            # Keep the previous encrypted file intact if writing fails.
            temporary_path = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                        dir=os.path.dirname(os.path.abspath(file_path)),
                        prefix=".actiondraw-", suffix=".tmp", delete=False) as f:
                    temporary_path = f.name
                    json.dump(encrypted_payload, f, ensure_ascii=False, separators=(",", ":"))
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temporary_path, file_path)
            finally:
                if temporary_path and os.path.exists(temporary_path):
                    os.unlink(temporary_path)

            self._current_file_path = file_path
            self.currentFilePathChanged.emit()
            self._add_to_recent(file_path)
            self._last_saved_snapshot = self._serialize_project_payload(payload_data)
            self.saveCompleted.emit(file_path)
            print(f"Project saved to: {file_path}")
            return True

        except (OSError, IOError) as e:
            error_msg = f"Failed to save project: {e}"
            self.errorOccurred.emit(error_msg)
            print(error_msg)
            return False
        except CryptoError as e:
            error_msg = f"Failed to save project: {e}"
            self.errorOccurred.emit(error_msg)
            print(error_msg)
            return False

    def _loadFromV1(self, project_data: Dict[str, Any]) -> List[Tab]:
        """Convert v1.0 format data to tabs structure.

        Args:
            project_data: Project data in v1.0 format (tasks + diagram at root).

        Returns:
            List containing a single Tab with the v1.0 data.
        """
        tasks_data = project_data.get("tasks", {"tasks": []})
        diagram_data = project_data.get("diagram", {"items": [], "edges": [], "strokes": []})
        return [Tab(name="Main", tasks=tasks_data, diagram=diagram_data, kanban_added_at=None)]

    @Slot(str)
    def loadProject(self, file_path: str) -> None:
        """Load a project from a JSON file.

        Supports both v1.0 (single tab) and v1.1 (multi-tab) formats.

        Args:
            file_path: Path to the project file
        """
        file_path = self._normalize_file_path(file_path)

        if not file_path:
            self.errorOccurred.emit("No file path specified")
            return

        if not os.path.exists(file_path):
            self.errorOccurred.emit(f"File not found: {file_path}")
            return

        self.projectAccessEnding.emit()
        # Validate incoming data before replacing the open project.
        key_material = None
        credentials = None

        try:
            with open(file_path, "r", encoding="utf-8") as f:
                project_data = json.load(f)

            if is_encrypted_envelope(project_data):
                credentials = self._prompt_encryption_credentials("load", file_path, project_data)
                if credentials is None:
                    return
                if credentials.use_yubikey:
                    self._begin_yubikey_interaction("load")
                try:
                    project_data, key_material = decrypt_and_derive_key_material(
                        project_data, credentials,
                    )
                finally:
                    if credentials.use_yubikey:
                        self._end_yubikey_interaction()

            if "mindmap" in project_data:
                MindMapController.decode(project_data["mindmap"])
            version = project_data.get("version", "1.0")
            active_tab = 0

            # Handle different versions
            if version == "1.0" or "tabs" not in project_data:
                # v1.0 format: convert to single-tab structure
                print(f"Loading v1.0 project, converting to multi-tab format")
                tabs = self._loadFromV1(project_data)
            else:
                # v1.1+ format: load tabs directly
                tabs_data = project_data.get("tabs", [])
                tabs = []
                for tab_data in tabs_data:
                    goal_start, goal_end = TabModel.normalizeGoalRange(
                        tab_data.get("goal_start_date"), tab_data.get("goal_end_date"))
                    tabs.append(Tab(
                        id=tab_data.get("id") or str(uuid.uuid4()),
                        name=tab_data.get("name", "Goal"),
                        goal_start_date=goal_start,
                        goal_end_date=goal_end,
                        tasks=tab_data.get("tasks", {"tasks": []}),
                        diagram=tab_data.get("diagram", {"items": [], "edges": [], "strokes": []}),
                        action_paint=tab_data.get("action_paint", {}),
                        causal_model=tab_data.get("causal_model", {}),
                        markdown_tabs=normalize_editor_tabs(tab_data.get("markdown_tabs"), fallback_text=""),
                        priority=tab_data.get("priority", 0),
                        priority_time_hours=tab_data.get("priority_time_hours", 1.01),
                        priority_subjective_value=tab_data.get("priority_subjective_value", 1.0),
                        priority_score=tab_data.get("priority_score", 0.0),
                        include_in_priority_plot=tab_data.get("include_in_priority_plot", True),
                        icon=tab_data.get("icon", ""),
                        color=tab_data.get("color", ""),
                        pinned=tab_data.get("pinned", False),
                        goals=tab_data.get("goals", []),
                        assessment=TabModel._normalizeAssessment(tab_data.get("assessment")),
                        kanban_duration_hours=tab_data.get("kanban_duration_hours", 1),
                        kanban_added_at=self._loaded_kanban_added_at(tab_data.get("kanban_added_at")),
                        kanban_status=TabModel._normalizeKanbanStatus(tab_data.get("kanban_status", "todo")),
                        kanban_slot_hour=TabModel._normalizeKanbanSlotHour(
                            TabModel._normalizeKanbanStatus(tab_data.get("kanban_status", "todo")),
                            tab_data.get("kanban_slot_hour", -1),
                        ),
                    ))
                active_tab = project_data.get("active_tab", 0)

            seen_tab_ids = set()
            for tab in tabs:
                try:
                    uuid.UUID(tab.id)
                except (ValueError, TypeError, AttributeError) as exc:
                    raise ValueError("Invalid tab ID") from exc
                if tab.id in seen_tab_ids:
                    raise ValueError("Duplicate tab ID")
                seen_tab_ids.add(tab.id)

            references = project_data.get("mindmap", {}).get("tab_references", {})
            if any(tab_id not in seen_tab_ids for tab_id in references.values()):
                raise ValueError("Mindmap reference points to a missing tab")

            # Only now discard the old project and its key. Until validation
            # succeeds, cancellation/corrupt input leaves the open project intact.
            self.scrubProjectData()
            if key_material is not None:
                self._cached_encryption_file_path = file_path
                self._cached_key_material = key_material
                key_material = None  # ownership transferred to the project
                self._cached_encryption_credentials = EncryptionCredentials(
                    passphrase=credentials.passphrase,
                    use_yubikey=credentials.use_yubikey,
                    yubikey_slot=credentials.yubikey_slot,
                )

            self._workspace_markdown_tabs = normalize_editor_tabs(
                project_data.get("workspace_markdown_tabs"),
                fallback_text="",
            )
            self._load_standalone_reminders(project_data.get("standalone_reminders", []))
            self.workspaceMarkdownTabsChanged.emit()
            self.currentTabMarkdownTabsChanged.emit()

            # Validate active_tab index
            if active_tab < 0 or active_tab >= len(tabs):
                active_tab = 0 if tabs else -1

            # Update tab model if available
            if self._tab_model is not None:
                self._tab_model.setTabs(tabs, active_tab,
                                        priority_scoring=project_data.get("priority_scoring") or {})

            self.mindmap.load(project_data.get("mindmap"))
            self._reset_day_priorities(project_data.get("day_priorities"))
            self.mindmap.migrate_causal_diagrams()
            self.mindmap.set_scope()
            self._setMindmapVisible(True)

            # Load the active tab's data into the models
            if tabs:
                active_tab_data = tabs[active_tab]
                self._task_model.from_dict(active_tab_data.tasks)
                self._diagram_model.from_dict(active_tab_data.diagram)

            self._current_file_path = file_path
            self.currentFilePathChanged.emit()
            self._add_to_recent(file_path)
            self._clearNavigationHistory()
            self._last_saved_snapshot = self._serialize_project_payload(self._build_project_data())
            self._record_project_open(file_path)
            self.loadCompleted.emit(file_path)
            print(f"Project loaded from: {file_path}")

        except json.JSONDecodeError as e:
            error_msg = f"Invalid project file format: {e}"
            self.errorOccurred.emit(error_msg)
            print(error_msg)
        except (OSError, IOError) as e:
            error_msg = f"Failed to load project: {e}"
            self.errorOccurred.emit(error_msg)
            print(error_msg)
        except (KeyError, TypeError, ValueError) as e:
            error_msg = f"Corrupted project file: {e}"
            self.errorOccurred.emit(error_msg)
            print(error_msg)
        except CryptoError as e:
            error_msg = f"Failed to load project: {e}"
            self.errorOccurred.emit(error_msg)
            print(error_msg)
        finally:
            if key_material is not None:
                key_material.scrub()

    @Slot(int)
    def drillToTask(self, task_index: int) -> None:
        """Focus a task in the current tab and notify UI to center on it."""
        if task_index < 0 or task_index >= self._task_model.rowCount():
            return

        focus_task = getattr(self._diagram_model, "focusTask", None)
        if callable(focus_task):
            focus_task(task_index)
        else:
            set_current_task = getattr(self._diagram_model, "setCurrentTask", None)
            if callable(set_current_task):
                set_current_task(task_index)

        self.taskDrillRequested.emit(task_index)

    @Slot(int, int)
    def openReminderTask(self, tab_index: int, task_index: int) -> None:
        """Open the tab and task targeted by a due reminder."""
        self.openTabTask(tab_index, task_index)

    @Slot(int, int)
    def openTabTask(self, tab_index: int, task_index: int) -> None:
        """Open a tab and focus a task index within that tab."""
        if self._tab_model is not None and not 0 <= tab_index < self._tab_model.tabCount:
            return
        if self._mindmap_visible or self._shouldCaptureNavigation(tab_index, task_index):
            self._pushNavigationSnapshot(self._currentNavigationSnapshot())
        if self._tab_model is not None:
            if self._tab_model.currentTabIndex != tab_index:
                self.switchTab(tab_index)
        self.showTabCanvas()
        self.drillToTask(task_index)

    def _kanbanTabIndex(self, tab_id: str) -> int:
        if self._tab_model is None:
            return -1
        return next((index for index, tab in enumerate(self._tab_model.getAllTabs())
                     if tab.id == tab_id), -1)

    @Slot(result='QVariantList')
    def getKanbanItems(self) -> List[Dict[str, Any]]:
        """Return one board card per scheduled tab or mindmap node."""
        items: List[Dict[str, Any]] = []
        if self._tab_model is not None:
            for index, tab in enumerate(self._tab_model.getAllTabs()):
                if tab.kanban_status == 'unscheduled':
                    continue
                items.append({
                    'itemId': 'tab:' + tab.id,
                    'sourceType': 'tab',
                    'sourceId': tab.id,
                    'tabIndex': index,
                    'name': tab.name,
                    'sourceLabel': 'Goal',
                    'icon': tab.icon or '▣',
                    'color': tab.color or '#4aa3ff',
                    'completionPercent': self._tab_model._calculateTabCompletion(tab),
                    'activeTaskTitle': self._tab_model._getActiveTaskTitle(tab),
                    'kanbanStatus': tab.kanban_status,
                    'kanbanSlotHour': tab.kanban_slot_hour,
                    'kanbanDurationHours': tab.kanban_duration_hours,
                })
        items.extend(self.mindmap.plannedNodeItems())
        return items

    @Slot(str, str, int, result=bool)
    def setKanbanItemPlacement(self, item_id: str, status: str, slot_hour: int = -1) -> bool:
        if item_id.startswith('tab:'):
            index = self._kanbanTabIndex(item_id[4:])
            return bool(self._tab_model is not None
                        and self._tab_model.setKanbanPlacement(index, status, slot_hour))
        if item_id.startswith('node:'):
            return self.mindmap.setNodeKanbanPlacement(item_id[5:], status, slot_hour)
        return False

    @Slot(str, int, result=bool)
    def setKanbanItemDuration(self, item_id: str, duration: int) -> bool:
        if item_id.startswith('tab:'):
            return bool(self._tab_model is not None and self._tab_model.setKanbanDuration(
                self._kanbanTabIndex(item_id[4:]), duration))
        if item_id.startswith('node:'):
            return self.mindmap.setNodeKanbanDuration(item_id[5:], duration)
        return False

    @Slot(str, result=bool)
    def removeKanbanItem(self, item_id: str) -> bool:
        """Unschedule a card without deleting its source object."""
        if item_id.startswith('tab:'):
            index = self._kanbanTabIndex(item_id[4:])
            return bool(self._tab_model is not None
                        and self._tab_model.setKanbanPlacement(index, 'unscheduled', -1))
        if item_id.startswith('node:'):
            return self.mindmap.removeNodeFromPlan(item_id[5:])
        return False

    def _matchingKanbanItems(self, status: str, slot_hour: int = -1):
        requested_slot = int(slot_hour)
        for item in self.getKanbanItems():
            if item['kanbanStatus'] != status:
                continue
            if status == 'in_progress' and requested_slot != -1:
                if not item['kanbanSlotHour'] <= requested_slot < item['kanbanSlotHour'] + item['kanbanDurationHours']:
                    continue
            yield item

    @Slot(int, result=bool)
    def postponeKanbanItems(self, start_hour: int) -> bool:
        try:
            start = int(start_hour)
        except (TypeError, ValueError):
            return False
        if not 8 <= start <= 17:
            return False
        changed = False
        for item in list(self.getKanbanItems()):
            hour = item['kanbanSlotHour']
            if item['kanbanStatus'] != 'in_progress' or hour < start or hour + item['kanbanDurationHours'] >= 18:
                continue
            changed = self.setKanbanItemPlacement(
                item['itemId'], 'in_progress', hour + 1) or changed
        return changed

    @Slot(str, int, result=bool)
    def clearKanbanItems(self, status: str, slot_hour: int = -1) -> bool:
        normalized = TabModel._normalizeKanbanStatus(status)
        if normalized in {'todo', 'unscheduled'}:
            return False
        changed = False
        for item in list(self._matchingKanbanItems(normalized, slot_hour)):
            changed = self.setKanbanItemPlacement(item['itemId'], 'todo', -1) or changed
        return changed

    @Slot(str, int, result=bool)
    def moveKanbanItemsBack(self, status: str, slot_hour: int = -1) -> bool:
        normalized = TabModel._normalizeKanbanStatus(status)
        targets = {
            'ready': ('todo', -1),
            'in_progress': ('ready', -1),
            'done': ('in_progress', 17),
        }
        if normalized not in targets:
            return False
        target_status, target_slot = targets[normalized]
        changed = False
        for item in list(self._matchingKanbanItems(normalized, slot_hour)):
            changed = self.setKanbanItemPlacement(
                item['itemId'], target_status, target_slot) or changed
        return changed

    @Slot(str)
    def openKanbanItem(self, item_id: str) -> None:
        if item_id.startswith('tab:'):
            index = self._kanbanTabIndex(item_id[4:])
            self.openKanbanTab(index)
            return
        if not item_id.startswith('node:'):
            return
        node_id = item_id[5:]
        if self.mindmap.map.find(node_id) is None:
            return
        current_index = self._tab_model.currentTabIndex if self._tab_model is not None else 0
        self._pushNavigationSnapshot(NavigationSnapshot(
            tab_index=current_index, view_kind='kanban'))
        self._saveCurrentTabState()
        self.mindmap.set_scope()
        self._setMindmapVisible(True)
        self.mindmap.reveal_reminder(node_id)

    @Slot(int)
    def openKanbanTab(self, tab_index: int) -> None:
        """Open a tab from the kanban board and keep back navigation to kanban."""
        if self._tab_model is None:
            return
        if tab_index < 0 or tab_index >= self._tab_model.tabCount:
            return

        self._pushNavigationSnapshot(NavigationSnapshot(tab_index=tab_index, view_kind="kanban"))
        self.switchTab(tab_index)

    @Slot(int)
    def drillToTab(self, task_index: int) -> None:
        """Switch to (or create) a tab for a task's subtasks."""
        if self._tab_model is None:
            return
        if task_index < 0 or task_index >= self._task_model.rowCount():
            return

        target_index = self._findOrCreateDrillTab(task_index)
        if target_index < 0:
            return

        if self._shouldCaptureNavigation(target_index):
            self._pushNavigationSnapshot(self._currentNavigationSnapshot())
        self.switchTab(target_index)

    @Slot(int, result=int)
    def addTaskToKanban(self, task_index: int) -> int:
        """Create or find a task's drill tab and place it in the kanban Ready lane."""
        if self._tab_model is None:
            return -1
        if task_index < 0 or task_index >= self._task_model.rowCount():
            return -1

        target_index = self._findOrCreateDrillTab(task_index)
        if target_index < 0:
            return -1
        self._tab_model.setKanbanPlacement(target_index, "ready", -1)
        return target_index

    def _findOrCreateDrillTab(self, task_index: int, task_model=None) -> int:
        """Return the tab backing a task drill target, creating it when needed."""
        task_model = task_model if task_model is not None else self._task_model
        if self._tab_model is None:
            return -1
        if task_index < 0 or task_index >= task_model.rowCount():
            return -1

        task_title = task_model.getTaskTitle(task_index).strip()
        if not task_title:
            return -1

        target_index = -1
        for idx, tab in enumerate(self._tab_model.getAllTabs()):
            if tab.name == task_title:
                target_index = idx
                break

        if target_index == -1:
            subtasks_data = task_model.getSubtasksData(task_index)
            diagram_data = {
                "items": [],
                "edges": [],
                "strokes": [],
                "current_task_index": -1,
            }
            self._tab_model.addTab(task_title)
            target_index = self._tab_model.tabCount - 1
            self._tab_model.setTabData(target_index, subtasks_data, diagram_data)

        return target_index

    @Slot()
    def goBack(self) -> None:
        """Restore the previous drill-navigation context."""
        if not self._navigation_back_stack:
            return

        while self._navigation_back_stack:
            was_enabled = bool(self._navigation_back_stack)
            snapshot = self._navigation_back_stack.pop()
            self._emitCanGoBackChanged(was_enabled)
            if self._tab_model is not None and snapshot.view_kind != "mindmap":
                if snapshot.tab_index < 0 or snapshot.tab_index >= self._tab_model.tabCount:
                    continue
            self._restoring_navigation = True
            try:
                self._restoreNavigationSnapshot(snapshot)
                if snapshot.view_kind in ("mindmap", "tab_mindmap"):
                    if snapshot.activity_filter:
                        self.mindmap.setActivityFilter(snapshot.activity_filter)
                    elif snapshot.date_filter:
                        self.mindmap.setDateFilter(snapshot.date_filter)
                    if self.mindmap._find(snapshot.selected_node):
                        self.mindmap.select(snapshot.selected_node)
            finally:
                self._restoring_navigation = False
            return

    @Slot(int, float, float, result=str)
    def addTabAsDrillTask(self, tab_index: int, x: float, y: float) -> str:
        """Create a task node titled after a tab so it can drill to that tab."""
        if self._tab_model is None:
            return ""
        if tab_index < 0 or tab_index >= self._tab_model.tabCount:
            return ""

        tabs = self._tab_model.getAllTabs()
        if tab_index >= len(tabs):
            return ""
        tab_name = str(tabs[tab_index].name or "").strip()
        if not tab_name:
            return ""

        add_task_from_text = getattr(self._diagram_model, "addTaskFromText", None)
        if not callable(add_task_from_text):
            return ""
        created_item_id = add_task_from_text(tab_name, x, y)
        return str(created_item_id or "")

    @Slot()
    def openRandomTab(self) -> None:
        """Wander to another tab using the normal state-saving switch flow."""
        if self._tab_model is None or self._tab_model.tabCount < 2:
            return
        candidates = [
            index for index in range(self._tab_model.tabCount)
            if index != self._tab_model.currentTabIndex
        ]
        self.switchTab(random.choice(candidates))

    @Slot(int)
    def switchTab(self, index: int) -> None:
        """Switch to a different tab, saving current state first.

        Args:
            index: Index of the tab to switch to.
        """
        if self._tab_model is None:
            return

        if index < 0 or index >= self._tab_model.tabCount:
            return
        self.mindmap.clearCalendarFilter()
        self._setMindmapVisible(False)

        # Save current tab state
        self._saveCurrentTabState()

        # Switch tab in tab model
        self._tab_model.setCurrentTab(index)

        # Load new tab data into models
        tab_data = self._tab_model.getCurrentTabData()
        self._task_model.from_dict(tab_data.tasks if tab_data else {"tasks": []})
        self._diagram_model.from_dict(tab_data.diagram if tab_data else {"items": [], "edges": [], "strokes": []})

        self._defaultTabView()
        self.currentTabMarkdownTabsChanged.emit()
        self.tabSwitched.emit()

    @Slot(int)
    def removeTab(self, index: int) -> None:
        """Remove a tab while keeping live models aligned with the surviving tab."""
        if self._tab_model is None:
            return
        if index < 0 or index >= self._tab_model.tabCount:
            return

        current_index = self._tab_model.currentTabIndex
        removing_current_tab = index == current_index

        if not removing_current_tab:
            self._saveCurrentTabState()

        self._tab_model.removeTab(index)

        if removing_current_tab:
            self.reloadCurrentTab()
        else:
            self.tabSwitched.emit()

    def _exchangeMindmapTabs(self, state):
        """Exchange only tabs owned by a mindmap history entry, returning its inverse."""
        model = self._tab_model
        ids = set(state['ids'])
        tabs = model.getAllTabs()
        surviving = [tab for tab in tabs if tab.id not in ids]
        self._saveCurrentTabState()
        current = model.getCurrentTabData()
        current_id = current.id if current else None
        inverse = {'ids': ids,
                   'tabs': [(index, copy.deepcopy(tab)) for index, tab in enumerate(tabs)
                            if tab.id in ids],
                   'active': current_id}
        for index, tab in sorted(state['tabs'], key=lambda entry: entry[0]):
            surviving.insert(min(index, len(surviving)), copy.deepcopy(tab))
        active_id = state.get('active', current_id)
        active = next((index for index, tab in enumerate(surviving) if tab.id == active_id),
                      min(model.currentTabIndex, len(surviving) - 1))
        model.restoreMindmapTabs(surviving, active)
        tab = model.getCurrentTabData()
        if (tab.id if tab else None) != current_id:
            tasks, diagram = (copy.deepcopy((tab.tasks, tab.diagram)) if tab else
                              ({"tasks": []}, {"items": [], "edges": [], "strokes": []}))
            self._task_model.from_dict(tasks)
            self._diagram_model.from_dict(diagram)
        self.currentTabMarkdownTabsChanged.emit()
        self.tabSwitched.emit()
        return inverse

    @Slot()
    def reloadCurrentTab(self) -> None:
        """Reload the current tab's data without saving first.

        Use this after tab deletion to load the new current tab's data
        without overwriting it with stale data from the deleted tab.
        """
        if self._tab_model is None:
            return

        tab_data = self._tab_model.getCurrentTabData()
        self._task_model.from_dict(tab_data.tasks if tab_data else {"tasks": []})
        self._diagram_model.from_dict(tab_data.diagram if tab_data else {"items": [], "edges": [], "strokes": []})

        self._defaultTabView()
        self.currentTabMarkdownTabsChanged.emit()
        self.tabSwitched.emit()
