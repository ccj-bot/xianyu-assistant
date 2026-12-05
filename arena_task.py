"""Arena runs: prefer opponents beaten in history, otherwise ten server spars."""
from __future__ import annotations

import asyncio
import time
import uuid

from arena_observation import parse_arena_combat_team, parse_arena_outcome
from arena_history import latest_arena_results
from arena_phase import parse_arena_phase
from arena_policy import (SparringCandidate, arena_stop_reason,
                          choose_sparring_target, evaluate_sparring, normalize_arena_policy)
from arena_runtime import resolve_arena_runtime
from arena_state import ArenaDataError, parse_arena_rank
from battle_daily import ArenaTarget, BattleDataError, parse_arena_targets
from game_client import GameError, role_summary
from task_control import WorkflowStopRequested
from weekly_events import _Invalid, _inventory

HOLD = frozenset({'in_flight', 'uncertain', 'interrupted'})
REPEATABLE_COMMANDS = frozenset({'arena_startarea', 'arena_getareatarget', 'fight_startpvp'})


def blocking_attempt(entry):
    """Hold unknown paid battles; sync/free spars may start a fresh observation.

    No old spar result is reused: each run still requires ten fresh trials.
    """
    if entry is None:
        return False
    return not isinstance(entry, dict) or (entry.get('status') in HOLD and (
        entry.get('ticketDecrease') is True or entry.get('command') not in REPEATABLE_COMMANDS))


NOTES = {
    'arena_target_reached': '已达到目标名次',
    'arena_tickets_low': '门票已不多于10张，停止挑战',
    'arena_ticket_reserve': '门票已不多于10张，停止挑战',
    'arena_time_closed': '当前不在北京时间06:00至22:00前，停止挑战',
    'arena_outside_hours': '当前不在北京时间06:00至22:00前，停止挑战',
    'arena_battle_limit': '已达到本轮场次上限',
    'arena_rank_unknown': '本人排名未知，停止挑战',
    'arena_tickets_unknown': '门票数量未知，停止挑战',
    'arena_clock_unknown': '游戏服务器时间未知，停止挑战',
    'arena_runtime': '未取得本端当前战斗版本或门票标识',
    'arena_phase': '竞技场同步回执不完整，请重新读取',
    'arena_team_changed': '竞技阵容已变化，请重新切磋',
    'arena_target_changed': '当轮对手已变化，请重新切磋',
    'arena_sparring_mismatch': '切磋阵容与竞技阵容不一致，停止挑战',
    'arena_sparring_unknown': '切磋胜负不完整，未发起正式挑战',
    'arena_sparring_tickets': '切磋后门票减少，已停止并保留待核实记录',
    'arena_no_qualified_target': '当轮没有历史最近交手获胜或切磋10场至少6胜的可挑战对手',
    'arena_unresolved': '上一次请求结果待核实，未重发或开始新的挑战',
    'arena_controls_changed': '控制状态发生变化，已停止本轮并丢弃旧切磋资格',
    'arena_restarted': '服务已重启，本轮已中断；再次启动将重新切磋',
    'arena_battle_shape': '战斗回执不完整，已停止',
    'role_shape': '角色或区服发生变化，已停止',
    'rejected': '游戏拒绝了请求，已停止',
    'uncertain': '请求结果待核实，未自动重发',
    'stopped': '已停止竞技场任务',
}


class _Halt(Exception):
    def __init__(self, reason, state='partial'):
        self.reason, self.state = reason, state


async def wait_interval():
    await asyncio.sleep(1)


def arena_options(options):
    policy = normalize_arena_policy(options)
    return {'targetRank': policy.target_rank, 'maxBattles': policy.max_battles,
            'maxCandidates': policy.max_candidates}


def mark_arena_interrupted(store, account_id):
    entry = store.setting('arenaAttempt:' + account_id)
    if isinstance(entry, dict) and entry.get('status') == 'in_flight':
        store.set_setting('arenaAttempt:' + account_id, {**entry, 'status': 'interrupted'})
    view = store.setting('arenaRun:' + account_id)
    # A restart between confirmed requests has no unknown action to hold,
    # but its old running view must not keep the editor permanently disabled.
    if isinstance(view, dict) and view.get('state') in ('queued', 'running', 'paused'):
        held = blocking_attempt(entry)
        reason = 'arena_unresolved' if held else 'arena_restarted'
        sparring = view.get('sparring')
        if isinstance(sparring, dict):
            sparring = {**sparring, 'qualified': None}
        store.set_setting('arenaRun:' + account_id,
                          {**view, 'state': 'uncertain' if held else 'interrupted',
                           'phase': 'finished', 'sparring': sparring,
                           'stopReason': reason, 'note': NOTES[reason]})


class _ArenaRun:
    def __init__(self, runner, job, account, client, credentials, role_params, summary, policy):
        self.runner, self.job, self.account = runner, job, account
        self.client, self.credentials = client, credentials
        self.params, self.summary, self.policy = role_params, summary, policy
        self.provider = runner.hub.provider(credentials)
        self.revision = runner.control_versions.get(job, 0)
        self.runtime = None
        self.body = None
        self.rank = self.score = self.tickets = self.clock = None
        self.tickets_exact = None
        self.history_results = {}
        self.formal_results = {}
        self.clock_read = time.monotonic()
        self.view = {'provider': self.provider, 'roleId': summary['roleId'],
                     'serverId': summary.get('serverId'), 'jobId': job,
                     'state': 'running', 'phase': 'reading', 'targetRank': policy.target_rank,
                     'currentRank': None, 'currentScore': None, 'ticketsRemaining': None, 'ticketsExact': None, 'sparring': None,
                     'battles': 0, 'wins': 0, 'skippedCandidates': [],
                     'selection': None, 'historyStatus': None,
                     'stopReason': None, 'note': ''}

    def publish(self, **changes):
        self.view.update(changes, observedAt=int(time.time()))
        # Large inventories must retain their exact value in browser JSON.
        public = dict(self.view)
        if type(public['ticketsRemaining']) is int and public['ticketsRemaining'] > 2 ** 53 - 1:
            public['ticketsRemaining'] = str(public['ticketsRemaining'])
        self.runner.store.set_setting('arenaRun:' + self.account, public)
        return public

    def finish(self, reason, state='partial'):
        note = NOTES.get(reason, '当前状态无法核实，已停止竞技场任务')
        if reason == 'arena_no_qualified_target' and self.view['skippedCandidates']:
            counts = {kind: sum(row['reason'] == kind for row in self.view['skippedCandidates'])
                      for kind in ('sparring_disabled', 'sparring_formation', 'history_loss', 'no_progress')}
            if counts['sparring_disabled']:
                note += '；其中' + str(counts['sparring_disabled']) + '名对手已关闭切磋'
            if counts['sparring_formation']:
                note += '；' + str(counts['sparring_formation']) + '名对手的切磋阵容与竞技防守阵容不同'
            if counts['history_loss']:
                note += '；' + str(counts['history_loss']) + '名对手最近一次交手落败'
            if counts['no_progress']:
                note += '；' + str(counts['no_progress']) + '名对手获胜后积分和排名均未改善，已换其他对手'
        if reason == 'rejected' and self.view.get('errorCode') is not None:
            note += '（错误码 ' + str(self.view['errorCode']) + '）'
        value = self.publish(state=state, phase='finished', stopReason=reason, note=note)
        self.runner.item(self.job, self.account, state, '竞技场冲榜', note)
        self.runner.store.log(self.job, self.account, note)
        return value

    def pending(self, status, **details):
        entry = self.runner.store.setting('arenaAttempt:' + self.account)
        if isinstance(entry, dict) and entry.get('status') == 'in_flight':
            self.runner.store.set_setting('arenaAttempt:' + self.account,
                                          {**entry, 'status': status, **details})

    async def checkpoint(self):
        await self.runner.checkpoint(self.job, self.account)
        if self.revision != self.runner.control_versions.get(self.job, 0):
            raise _Halt('arena_controls_changed')

    async def snapshot(self):
        await self.checkpoint()
        body = await self.client.request('role_getroleinfo', self.params)
        actual = role_summary(body, self.credentials)
        if (actual['roleId'] != self.summary['roleId']
                or actual.get('serverId') != self.summary.get('serverId')):
            raise GameError('role_shape')
        rank_body = await self.client.request('arena_getarearank',
                                             {'rankType': 2, 'minRank': 0, 'maxRank': 0})
        rank = parse_arena_rank(rank_body, provider=self.provider,
                                own_role_id=actual['roleId'], own_server_id=actual.get('serverId'))
        self.rank = rank['rank']
        self.score = rank['score']
        self.clock = getattr(self.client, 'server_time_ms', None)
        self.clock_read = time.monotonic()
        if type(self.clock) is not int:
            raise _Halt('arena_clock_unknown')
        try:
            inventory = _inventory(body.get('role', body), self.runtime['ticketItemId'], self.clock)
        except _Invalid:
            raise _Halt('arena_tickets_unknown') from None
        # The full role response can omit expireItems. Independently verified
        # regular stock is still a lower bound; never invent an empty expiry
        # map or label that lower bound as an exact combined inventory.
        regular_only = (inventory['regularState'] == 'known'
                        and inventory['expireItemsState'] == 'missing')
        if not inventory['complete'] and not regular_only:
            self.publish(currentRank=self.rank, ticketsRemaining=None, ticketsExact=None)
            raise _Halt('arena_tickets_unknown')
        self.tickets, self.body = inventory['available'], body
        self.tickets_exact = inventory['complete']
        await self.checkpoint()
        self.publish(currentRank=self.rank, currentScore=self.score, ticketsRemaining=self.tickets,
                     ticketsExact=self.tickets_exact)

    def check_limits(self):
        clock = self.clock
        if type(clock) is int:
            clock += int((time.monotonic() - self.clock_read) * 1000)
        reason = arena_stop_reason(rank=self.rank, tickets_remaining=self.tickets,
                                   server_time_ms=clock, battles=self.view['battles'], policy=self.policy)
        if reason == 'arena_ticket_reserve' and self.tickets_exact is False:
            reason = 'arena_tickets_unknown'
        if reason:
            raise _Halt(reason, 'done' if reason == 'arena_target_reached' else 'partial')

    async def send(self, command, params, parse):
        """Persist intent before dispatch; only a parsed, rebound receipt clears it."""
        await self.checkpoint()
        self.check_limits()
        before_tickets = self.tickets
        entry = {'id': uuid.uuid4().hex, 'jobId': self.job, 'provider': self.provider,
                 'roleId': self.summary['roleId'], 'serverId': self.summary.get('serverId'),
                 'command': command, 'targetRoleId': str(params['targetId']) if 'targetId' in params else None,
                 'status': 'in_flight', 'requestedAt': int(time.time())}
        self.runner.store.set_setting('arenaAttempt:' + self.account, entry)
        try:
            response = await self.client.request(command, params)
            value = parse(response)
            await self.snapshot()
            if command == 'fight_startpvp' and self.tickets < before_tickets:
                self.pending('uncertain', ticketDecrease=True)
                raise _Halt('arena_sparring_tickets', 'uncertain')
        except GameError as exc:
            self.pending('rejected' if exc.kind == 'rejected' else 'uncertain', errorCode=exc.code)
            raise
        except BaseException:
            self.pending('uncertain')
            raise
        self.pending('confirmed')
        return value

    async def combat_team(self, role_id):
        await self.checkpoint()
        response = await self.client.request('role_gettargetteam',
                    {'targetId': int(role_id), 'teamType': 1, 'cCMonsterId': 0})
        await self.checkpoint()
        return parse_arena_combat_team(response, role_id=role_id)

    async def read_history(self):
        await self.checkpoint()
        self.publish(phase='history', selection=None, sparring=None)
        try:
            body = await self.client.request('arena_getbattlerecord', {})
            latest = latest_arena_results(body, provider=self.provider,
                own_role_id=self.summary['roleId'], own_server_id=self.summary.get('serverId'))
        except ArenaDataError:
            latest, status = {}, 'unknown'
        except GameError as exc:
            if exc.kind != 'rejected':
                raise
            latest, status = {}, 'unknown'
        else:
            status = 'known'
        # Bind a completed read to the same verified role and server again.
        await self.snapshot()
        self.check_limits()
        self.history_results = {**latest, **self.formal_results}
        self.publish(historyStatus=status)

    def outcome(self, body, target):
        return parse_arena_outcome(body, provider=self.provider,
                                   own_role_id=self.summary['roleId'], target_role_id=target.role_id)

    async def qualify(self, target, batch):
        self.publish(selection={'source': 'sparring', 'targetRoleId': target.role_id})
        own = await self.combat_team(self.summary['roleId'])
        opponent = await self.opponent_team(target.role_id)
        if opponent is None:
            return None, own, opponent
        results = []
        for _ in range(10):
            await self.snapshot()
            self.check_limits()
            self.publish(phase='sparring', note='', sparring={'targetRoleId': target.role_id,
                         'trials': len(results), 'wins': sum(result is True for result in results),
                         'qualified': None})
            try:
                result = await self.send('fight_startpvp',
                    {'targetId': int(target.role_id), 'battleVersion': self.runtime['battleVersion']},
                    lambda body: self.outcome(body, target))
            except GameError as exc:
                # Observed server rejection 4100050: 对方已关闭切磋.
                # This is a candidate's preference, not a failure of this run.
                if exc.kind != 'rejected' or exc.code != 4100050:
                    raise
                self.publish(skippedCandidates=self.view['skippedCandidates'] + [
                    {'targetRoleId': target.role_id, 'reason': 'sparring_disabled', 'errorCode': exc.code}],
                    sparring={'targetRoleId': target.role_id, 'trials': len(results),
                              'wins': sum(results), 'qualified': False},
                    note='对手已关闭切磋，已跳过并继续筛选')
                return None, own, opponent
            if (result['leftFormationFingerprint'] != own['formationFingerprint']
                    or result['rightFormationFingerprint'] != opponent['formationFingerprint']):
                # Some players save a different arena defense from their duel
                # team. Their duel wins cannot qualify that defense, but other
                # candidates in this batch can still be evaluated.
                self.publish(skippedCandidates=self.view['skippedCandidates'] + [
                    {'targetRoleId': target.role_id, 'reason': 'sparring_formation'}],
                    sparring={'targetRoleId': target.role_id, 'trials': len(results),
                              'wins': sum(results), 'qualified': False},
                    note='切磋阵容与竞技防守阵容不同，已跳过并继续筛选')
                return None, own, opponent
            if result['timedOut'] is True:
                raise _Halt('arena_sparring_unknown')
            results.append(result['isWin'])
            assessed = evaluate_sparring(results)
            self.publish(sparring={'targetRoleId': target.role_id, 'trials': assessed.trials,
                                  'wins': assessed.wins, 'qualified': assessed.qualified})
            await wait_interval()
        candidate = SparringCandidate(target, batch, tuple(results))
        selected = choose_sparring_target([candidate], batch_id=batch,
                                          own_role_id=self.summary['roleId'])
        return selected, own, opponent

    async def opponent_team(self, role_id):
        try:
            return await self.combat_team(role_id)
        except GameError as exc:
            if exc.kind != 'arena_battle_shape':
                raise
            self.publish(skippedCandidates=self.view['skippedCandidates'] + [
                {'targetRoleId': role_id, 'reason': 'opponent_team_unknown'}],
                note='此对手阵容暂未读全，继续筛选其他对手')
            return None

    async def fight(self, target, own, opponent):
        runtime = await resolve_arena_runtime(self.credentials, self.provider)
        if (runtime['battleVersion'] != self.runtime['battleVersion']
                or runtime['sourceVersion'] != self.runtime['sourceVersion']):
            raise _Halt('arena_team_changed')
        # Like the native client, challenge the qualified selection directly.
        # Another matching request can return a different random candidate list.
        current_own = await self.combat_team(self.summary['roleId'])
        current_opponent = await self.combat_team(target.role_id)
        if current_own['formationFingerprint'] != own['formationFingerprint']:
            raise _Halt('arena_team_changed')
        if current_opponent['formationFingerprint'] != opponent['formationFingerprint']:
            raise _Halt('arena_target_changed')
        await self.snapshot()
        self.check_limits()
        self.publish(phase='fighting')
        result = await self.send('fight_startareaarena',
            {'targetId': int(target.role_id), 'battleVersion': self.runtime['battleVersion']},
            lambda body: self.outcome(body, target))
        self.publish(battles=self.view['battles'] + 1)
        if (result['leftFormationFingerprint'] != own['formationFingerprint']
                or result['rightFormationFingerprint'] != opponent['formationFingerprint']):
            raise _Halt('arena_sparring_mismatch')
        if result['timedOut'] is True:
            raise _Halt('arena_battle_shape')
        self.publish(wins=self.view['wins'] + int(result['isWin']))
        return result['isWin']

    async def execute(self):
        held = self.runner.store.setting('arenaAttempt:' + self.account)
        if blocking_attempt(held):
            raise _Halt('arena_unresolved', 'uncertain')
        self.runtime = await resolve_arena_runtime(self.credentials, self.provider)
        await self.snapshot()
        self.check_limits()

        await self.send('arena_startarea', {},
            lambda body: parse_arena_phase(body, own_role_id=self.summary['roleId'],
                                           server_time_ms=self.client.server_time_ms))
        excluded = set()
        while True:
            await self.snapshot()
            self.check_limits()
            targets = await self.send('arena_getareatarget', {'refresh': False},
                lambda body: parse_arena_targets(body, provider=self.provider,
                                                 own_role_id=self.summary['roleId']))
            await self.read_history()
            # Native formal challenges take a role ID directly. A known winner
            # in the player's own history need not reappear in the random list.
            matched = {target.role_id for target in targets}
            targets = list(targets) + [ArenaTarget(role_id, row.get('opponentName'), None, None)
                for role_id, row in self.history_results.items()
                if row['isWin'] and role_id not in matched]
            targets = sorted(targets,
                key=lambda target: not self.history_results.get(target.role_id, {}).get('isWin', False)
                )[:self.policy.max_candidates]
            batch = uuid.uuid4().hex
            qualified = False
            for target in targets:
                if target.role_id in excluded:
                    continue
                historical = self.history_results.get(target.role_id)
                if historical is not None and not historical['isWin']:
                    self.publish(skippedCandidates=self.view['skippedCandidates'] + [
                        {'targetRoleId': target.role_id, 'reason': 'history_loss'}])
                    excluded.add(target.role_id)
                    continue
                if historical is not None:
                    own = await self.combat_team(self.summary['roleId'])
                    opponent = await self.opponent_team(target.role_id)
                    if opponent is None:
                        excluded.add(target.role_id)
                        continue
                    self.publish(sparring=None, selection={
                        'source': 'history', 'targetRoleId': target.role_id,
                        'recordId': historical.get('id'), 'isAttack': historical.get('isAttack'),
                        'created': historical.get('created')},
                        note='历史最近交手获胜，直接挑战')
                else:
                    candidate, own, opponent = await self.qualify(target, batch)
                    if candidate is None:
                        excluded.add(target.role_id)
                        continue
                before_rank, before_score = self.rank, self.score
                try:
                    won = await self.fight(target, own, opponent)
                except GameError as exc:
                    # Native ParamError is a definitive refusal, not an unknown
                    # battle. Try another candidate, never resend this target.
                    if exc.kind != 'rejected' or exc.code != 200020:
                        raise
                    excluded.add(target.role_id)
                    self.publish(skippedCandidates=self.view['skippedCandidates'] + [
                        {'targetRoleId': target.role_id, 'reason': 'formal_target_rejected',
                         'errorCode': exc.code}], note='游戏拒绝了此目标，继续筛选其他对手')
                    await wait_interval()
                    continue
                self.formal_results[target.role_id] = {
                    'opponentRoleId': target.role_id, 'isWin': won, 'isAttack': True,
                    'created': self.clock, 'id': None}
                if not won:
                    excluded.add(target.role_id)
                elif (before_rank > 0 and self.rank >= before_rank
                        and before_score is not None and self.score is not None
                        and self.score <= before_score):
                    excluded.add(target.role_id)
                    self.publish(skippedCandidates=self.view['skippedCandidates'] + [
                        {'targetRoleId': target.role_id, 'reason': 'no_progress'}],
                        note='本场获胜但积分和排名均未改善，继续寻找其他对手')
                qualified = True
                break
            if not qualified:
                raise _Halt('arena_no_qualified_target')
            await wait_interval()


async def run_arena(runner, job_id, account_id, client, credentials, role_params, summary, options):
    policy = normalize_arena_policy(options)
    run = _ArenaRun(runner, job_id, account_id, client, credentials, role_params, summary, policy)
    try:
        await run.execute()
    except _Halt as exc:
        entry = runner.store.setting('arenaAttempt:' + account_id)
        unresolved = blocking_attempt(entry)
        return run.finish(exc.reason, 'uncertain' if unresolved else exc.state)
    except (WorkflowStopRequested, asyncio.CancelledError):
        run.pending('interrupted')
        entry = runner.store.setting('arenaAttempt:' + account_id)
        held = blocking_attempt(entry)
        run.finish('arena_unresolved' if held else 'stopped',
                   'uncertain' if held else 'stopped')
        raise
    except (ArenaDataError, BattleDataError):
        run.pending('uncertain')
        return run.finish('arena_battle_shape', 'uncertain')
    except Exception as exc:
        entry = runner.store.setting('arenaAttempt:' + account_id)
        held = blocking_attempt(entry)
        run.pending('uncertain')
        reason = exc.kind if isinstance(exc, GameError) else 'uncertain'
        if isinstance(exc, GameError) and exc.kind == 'rejected':
            run.publish(errorCode=exc.code)
        outstanding = isinstance(entry, dict) and entry.get('status') in HOLD
        return run.finish(reason, 'uncertain' if held or outstanding else 'rejected')
