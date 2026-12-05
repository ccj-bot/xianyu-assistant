"""Execution of the bounded, read-only arena/tower snapshot task."""
from __future__ import annotations

import time

from battle_daily import BattleDataError, parse_tower, probe_plan
from game_client import GameError, role_summary
from arena_state import ArenaDataError, parse_arena_rank, parse_arena_records, parse_arena_team


ARENA_PARSERS = {'arena_getarearank': ('rank', parse_arena_rank),
                 'arena_getbattlerecord': ('history', parse_arena_records),
                 'team_getallteam': ('team', parse_arena_team)}


def _arena_read(command, body, provider, summary):
    """Summarize a known command without retaining its raw response."""
    key, parser = ARENA_PARSERS[command]
    try:
        value = parser(body, provider=provider, own_role_id=summary['roleId'],
                       own_server_id=summary.get('serverId'))
    except ArenaDataError as exc:
        value = {'status': 'unknown', 'reason': exc.kind}
    return key, value


async def run_battle_read(runner, job_id, account_id, client, credentials, role_params, summary):
    """Publish parsed fields after controls and identity are rechecked.

    Only audited arena fields are retained; current free limits remain unknown.
    Read acknowledgments never imply permission to fight. Raw response bodies
    are never persisted. A final complete role query supplies the state to parse;
    control changes discard the entire interrupted observation before publishing.
    """
    provider = runner.hub.provider(credentials)
    while True:
        await runner.checkpoint(job_id, account_id)
        revision = runner.control_versions.get(job_id, 0)
        reads = []
        arena = {'rank': {'status': 'unknown', 'reason': 'not_read'},
                 'history': {'status': 'unknown', 'reason': 'not_read'},
                 'team': {'status': 'unknown', 'reason': 'not_read'},
                 'freeRemaining': None, 'freeReason': '动态上限和服务器日边界尚未核实'}
        for command, title, params in probe_plan(provider):
            await runner.checkpoint(job_id, account_id)
            try:
                body = await client.request(command, dict(params))
            except GameError as exc:
                # An explicit refusal of an optional arena read does not turn
                # unknown into zero or prevent the independent tower snapshot.
                if command not in ARENA_PARSERS or exc.kind != 'rejected':
                    raise
                body = None
            await runner.checkpoint(job_id, account_id)
            reads.append({'command': command, 'title': title,
                          'status': 'received' if isinstance(body, dict) else 'unrecognized'})
            if command in ARENA_PARSERS:
                key, value = _arena_read(command, body, provider, summary)
                arena[key] = value
        current = await client.request('role_getroleinfo', role_params)
        await runner.checkpoint(job_id, account_id)
        if revision != runner.control_versions.get(job_id, 0):
            continue
        actual = role_summary(current, credentials)
        if (actual['roleId'] != summary['roleId']
                or actual.get('serverId') != summary.get('serverId')):
            raise GameError('role_shape')
        try:
            tower = parse_tower(current, provider=provider)
        except BattleDataError:
            raise GameError('battle_shape') from None
        observed = {
            'provider': provider, 'roleId': tower.role_id, 'serverId': actual.get('serverId'),
            'tower': {'stageId': tower.stage_id, 'energy': tower.energy,
                      'energyRecoveryTime': tower.energy_recovery_time,
                      'rewardIds': sorted(tower.reward_ids),
                      'pendingRewardId': tower.pending_reward_id,
                      'hasBattleTeam': tower.has_battle_team},
            'arena': arena,
            'reads': reads, 'observedAt': int(time.time()),
        }
        runner.store.set_setting('battle:' + account_id, observed)
        complete = all(arena[key]['status'] == 'known' for key in ('rank', 'history'))
        note = '已读取爬塔、本人排名和战报' if complete else '已读取爬塔状态；部分竞技场字段未知'
        runner.item(job_id, account_id, 'done', '竞技场与爬塔状态', note)
        runner.store.log(job_id, account_id, note + '（只读）')
        return observed
