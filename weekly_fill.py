"""Fill only each freshly observed current recruit/box round.

The existing weekly executor owns material planning, cooldowns, identity and
progress verification. This adapter freezes the observed period/current round,
shares one action budget, and merges single-event publications for the UI.
It never accepts an external targetRounds value or selects a round reward.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
from copy import deepcopy
import time

from game_client import GameError
from task_control import WorkflowStopRequested
from weekly_events import weekly_events_view
from weekly_task import NAMES, candidate_config, run_weekly, weekly_options

MATERIAL_COMMANDS = frozenset({'hero_recruit', 'item_openbox'})
LIST_FIELDS = ('events', 'roundRewards', 'blocked', 'skipped')


def weekly_fill_options(raw=None):
    """Only eventTypes and a single account-wide maxActions limit are accepted."""
    raw = {} if raw is None else raw
    if type(raw) is not dict or set(raw) - {'eventTypes', 'maxActions'}:
        raise ValueError('补齐当前轮只接受活动类型和总操作批次上限')
    value = weekly_options({'eventTypes': raw.get('eventTypes', [1, 2]),
                            'maxActions': raw.get('maxActions', 5000)})
    return {'eventTypes': value['eventTypes'], 'maxActions': value['maxActions']}


def _type(row):
    if not isinstance(row, Mapping):
        raise GameError('protocol')
    if type(row.get('type')) is int and row['type'] in NAMES:
        return row['type']
    return next((typ for typ, name in NAMES.items() if row.get('name') == name), None)


def _number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and len(value) <= 1000 and value.isascii() and value.isdecimal():
        return int(value)
    raise GameError('protocol')


class _Aggregate:
    def __init__(self, store, account_id, initial, targets):
        self.store, self.key, self.initial = store, 'weekly:' + account_id, deepcopy(initial)
        self.parts, self.active, self.targets = {}, None, deepcopy(targets)
        self.extra_blocked = []
        self.last_action = None

    def merge(self, typ, value):
        if not isinstance(value, dict) or any(not isinstance(value.get(key), list) for key in LIST_FIELDS):
            raise GameError('protocol')
        self.parts[typ] = deepcopy(value)
        self.active = typ
        if value.get('lastAction') is not None:
            self.last_action = deepcopy(value['lastAction'])
        self.publish('running')

    def publish(self, state):
        result = deepcopy(self.initial)
        for field in LIST_FIELDS:
            # Initial untouched events remain visible while another executes.
            result[field] = [deepcopy(row) for row in self.initial.get(field, [])
                             if _type(row) not in self.parts]
            for typ, part in self.parts.items():
                result[field].extend(deepcopy(part[field]))
        result['blocked'].extend(deepcopy(self.extra_blocked))
        result.update(status=state, observedAt=int(time.time()), targetRounds=None,
                      fillCurrentRound=True, fillTargets=deepcopy(self.targets))
        for field in ('attemptedActions', 'completedActions'):
            result[field] = sum(_number(part.get(field, 0)) for part in self.parts.values())
        for field in ('requestedMaterials', 'progressGained'):
            combined = {}
            for part in self.parts.values():
                values = part.get(field, {})
                if not isinstance(values, dict):
                    raise GameError('protocol')
                for key, value in values.items():
                    combined[key] = combined.get(key, 0) + _number(value)
            result[field] = combined
        result['lastAction'] = deepcopy(self.last_action)
        result = weekly_events_view(result)
        self.store.set_setting(self.key, result)
        return result


class _MergedStore:
    def __init__(self, aggregate, typ):
        self.aggregate, self.typ = aggregate, typ

    def __getattr__(self, name):
        return getattr(self.aggregate.store, name)

    def set_setting(self, key, value):
        if key == self.aggregate.key:
            self.aggregate.merge(self.typ, value)
        else:
            self.aggregate.store.set_setting(key, value)


class _RunnerView:
    def __init__(self, runner, store):
        self.original, self.store = runner, store

    def __getattr__(self, name):
        return getattr(self.original, name)


class _FrozenClient:
    def __init__(self, client, targets, version, maximum, config_guard):
        self.original, self.targets = client, deepcopy(targets)
        self.version, self.maximum, self.attempted = version, maximum, 0
        self.config_guard = config_guard

    def __getattr__(self, name):
        return getattr(self.original, name)

    def _check_activity(self, body):
        if not isinstance(body, Mapping):
            raise GameError('protocol')
        activity = body.get('activity') if isinstance(body.get('activity'), Mapping) else body
        entries = activity.get('activity')
        if not isinstance(entries, list):
            raise GameError('protocol')
        for target in self.targets:
            matches = [row for row in entries if isinstance(row, Mapping) and row.get('type') == target['type']]
            if len(matches) != 1:
                raise GameError('uncertain')
            entry = matches[0]
            data = entry.get('data')
            if (entry.get('id') != target['activityId'] or entry.get('openTime') != target['period']['start']
                    or entry.get('endTime') != target['period']['end'] or not isinstance(data, Mapping)
                    or data.get('rounds') != target['maxRounds'] or not isinstance(data.get('rewards'), list)
                    or [row.get('num') if isinstance(row, Mapping) else None for row in data['rewards']] != target['thresholds']):
                raise GameError('uncertain')

    async def request(self, command, params):
        if not self.config_guard():
            raise GameError('uncertain')
        if command in MATERIAL_COMMANDS:
            if self.attempted >= self.maximum:
                raise GameError('uncertain')
            self.attempted += 1
        response = await self.original.request(command, params)
        if command == 'activity_get':
            self._check_activity(response)
        elif command == 'system_getdatabundlever' and self.version is not None:
            if not isinstance(response, Mapping) or response.get('dataBundleVer') != self.version:
                raise GameError('uncertain')
        return response


async def run_weekly_fill(runner, job_id, account_id, client, credentials, role_params, summary, options=None):
    options = weekly_fill_options(options)
    # The existing read path yields fresh, provider-scoped currentRound values
    # and round reward entitlements without spending or claiming anything.
    await run_weekly(runner, job_id, account_id, client, credentials, role_params, summary,
                     execute=False, options={'eventTypes': options['eventTypes']})
    initial = runner.store.setting('weekly:' + account_id)
    if not isinstance(initial, dict) or not isinstance(initial.get('events'), list):
        raise GameError('protocol')
    targets = []
    for event in initial['events']:
        if event.get('type') not in options['eventTypes']:
            raise GameError('protocol')
        targets.append({key: deepcopy(event[key]) for key in
                       ('type', 'activityId', 'period', 'maxRounds', 'thresholds', 'currentRound')})
        targets[-1]['targetRounds'] = event['currentRound']
    provider = runner.hub.provider(credentials)
    config = candidate_config(runner.store, provider, summary['serverId'])
    version = config.get('version') if isinstance(config, Mapping) and isinstance(config.get('version'), str) else None
    initial.update(provider=provider, roleId=summary['roleId'], serverId=summary['serverId'], configVersion=version)
    aggregate = _Aggregate(runner.store, account_id, initial, targets)
    frozen = _FrozenClient(client, targets, version, options['maxActions'],
        lambda: candidate_config(runner.store, provider, summary['serverId']) == config)
    try:
        aggregate.publish('running')
        for typ in options['eventTypes']:
            target = next((target for target in targets if target['type'] == typ), None)
            if target is None:
                continue
            event = next(event for event in initial['events'] if event['type'] == typ)
            # A round already at its advertised threshold, including the final
            # completed round, needs no material dispatch or invented claim.
            if event['currentNum'] >= event['roundTarget']:
                continue
            remaining = options['maxActions'] - frozen.attempted
            if remaining <= 0:
                aggregate.extra_blocked.append({'name': NAMES[typ], 'code': 'fill_action_limit',
                                                 'reason': '达到补齐当前轮的总操作批次上限'})
                break
            await runner.checkpoint(job_id, account_id)
            view = _RunnerView(runner, _MergedStore(aggregate, typ))
            await run_weekly(view, job_id, account_id, frozen, credentials, role_params, summary,
                             execute=True, options={'eventTypes': [typ], 'targetRounds': target['targetRounds'],
                                                    'maxActions': remaining})
            part = aggregate.parts.get(typ)
            if not part or part.get('status') not in ('done', 'partial'):
                raise GameError('uncertain')
        current = aggregate.publish('running')
        pending_choice = any(row.get('status') != 'claimed' for row in current['roundRewards'])
        state = 'partial' if (current['blocked'] or aggregate.extra_blocked or pending_choice
                              or any(part.get('status') == 'partial' for part in aggregate.parts.values())) else 'done'
        result = aggregate.publish(state)
        runner.item(job_id, account_id, state, '补齐当前轮',
                    f'已复核 {result["completedActions"]} 次推进；仅补齐开始时的当前轮')
        return result
    except WorkflowStopRequested:
        aggregate.publish('stopped')
        raise
    except asyncio.CancelledError:
        aggregate.publish('interrupted')
        raise
    except Exception:
        aggregate.publish('uncertain')
        raise
