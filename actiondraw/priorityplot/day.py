"""Saved agenda ranks and effort/value estimates for individual dates."""

import copy
import math
from datetime import date

from .model import compute_priority_score


class DayPriorities:
    def __init__(self, payload=None):
        self._days = {}
        if not isinstance(payload, dict):
            return
        for day, saved in payload.items():
            if not self.valid_date(day) or not isinstance(saved, dict):
                continue
            raw_order = saved.get('order')
            order = []
            if isinstance(raw_order, list):
                order = list(dict.fromkeys(item for item in raw_order if isinstance(item, str) and item))
            points = {}
            raw_points = saved.get('points')
            if isinstance(raw_points, dict):
                for activity_id, point in raw_points.items():
                    if (isinstance(activity_id, str) and activity_id and isinstance(point, list) and len(point) == 2
                            and self.valid_point(*point)):
                        points[activity_id] = point.copy()
            if order or points:
                self._days[day] = {'order': order, 'points': points}

    @staticmethod
    def valid_date(day):
        try:
            return isinstance(day, str) and date.fromisoformat(day).isoformat() == day
        except ValueError:
            return False

    @staticmethod
    def valid_point(minutes, value):
        return (type(minutes) is int and 1 <= minutes <= 1440
                and type(value) in (int, float) and 0 <= value <= 10)

    def to_dict(self):
        return copy.deepcopy(self._days)

    def entries(self, day, activities):
        saved = self._days.get(day, {})
        order = [activity_id for activity_id in saved.get('order', []) if activity_id in activities]
        ranks = {activity_id: rank for rank, activity_id in enumerate(order, 1)}
        points = saved.get('points', {})
        entries = []
        for activity_id in sorted(activities, key=lambda key: (ranks.get(key, math.inf), key)):
            minutes, value = points.get(activity_id, (60, 1))
            entries.append({'id': activity_id, 'name': activities[activity_id],
                            'rank': ranks.get(activity_id, 0), 'minutes': minutes, 'value': value,
                            'score': compute_priority_score(value, 1 + minutes / 60)})
        return entries

    def _set_order(self, day, activities, order):
        saved = self._days.setdefault(day, {'order': [], 'points': {}})
        previous = saved['order']
        remaining = iter(order)
        updated = []
        # Reuse the active slots and keep entries for activities that moved away.
        for activity_id in previous:
            replacement = next(remaining, None) if activity_id in activities else activity_id
            if replacement is not None:
                updated.append(replacement)
        updated.extend(remaining)
        saved['order'] = updated
        if not updated and not saved['points']:
            del self._days[day]
        return updated != previous

    def set_rank(self, day, activities, activity_id, rank):
        previous = self._days.get(day, {}).get('order', [])
        order = [key for key in previous if key in activities and key != activity_id]
        if not 0 <= rank <= len(order) + 1:
            return False
        if rank:
            order.insert(rank - 1, activity_id)
        return self._set_order(day, activities, order)

    def set_point(self, day, activity_id, minutes, value):
        if not self.valid_point(minutes, value):
            return False
        point = [minutes, value]
        if point == self._days.get(day, {}).get('points', {}).get(activity_id, [60, 1]):
            return False
        saved = self._days.setdefault(day, {'order': [], 'points': {}})
        points = saved['points']
        if point == [60, 1]:
            points.pop(activity_id)
            if not saved['order'] and not points:
                del self._days[day]
        else:
            points[activity_id] = point
        return True

    def apply_plot_order(self, day, activities):
        entries = self.entries(day, activities)
        entries.sort(key=lambda entry: -entry['score'])
        return self._set_order(day, activities, [entry['id'] for entry in entries])
