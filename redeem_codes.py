"""Pure provider-scoped code banks, one-attempt plans, and marker verification.

Game command and marker were checked independently in CS/WS CDKeyManager and
Dream's installed gameplay; current Dream 607 declarations confirm the command
and SyncRewardResp wire schema. No code below opens a connection. Seed codes
are user-provided candidates, never a claim that a code is currently valid.

Queue contract: persist scoped in_flight history BEFORE every request; send
one code, read a new complete role, verify, update history, then replan. Missing
initial statistics permits one first attempt with explicitly unknown history.
The marker verifier remains strict when a post-write marker is missing. The
separate receipt classifier can recognize audited server status or a valid
reward receipt; its caller must still read and bind the same role/server before
recording that terminal outcome. Receipts do not independently verify assets.
Timeout, interruption and unclassified results never permit automatic replay.
"""
from __future__ import annotations

from collections.abc import Mapping
import re
import unicodedata

PROVIDERS = frozenset({'cs', 'wushuang', 'dream', 'dianfeng'})
REDEEM_COMMAND = 'system_claimcdkreward'
MAX_CODES = 200
MAX_HISTORY = 10000
MAX_REWARD_ROWS = 1000
MAX_CODE_CHARS = 128
MAX_CODE_BYTES = 512
MAX_INPUT_CHARS = 65536
MAX_INT = 2 ** 53 - 1
MAX_COUNT = 2 ** 256 - 1
PLATFORM_TYPES = frozenset({'android', 'ios', 'h5', 'h5web', 'wx', 'qq', 'bytedance', 'huawei'})
# These profiles follow the user's Android emulator CS/Dream clients and the
# inspected WS h5 transport. They are PLATFORM values, never platformExt='mix'.
DEFAULT_PLATFORMS = {'cs': 'android', 'wushuang': 'h5', 'dream': 'android', 'dianfeng':'android'}
DEFAULT_CODES = {
    'dianfeng': (),
    'cs': tuple('kq' + str(i).zfill(3) for i in range(1, 11)) + ('cs001',),
    'wushuang': (),
    'dream': ('VIP666', 'VIP888', 'VIP999', 'qixi520', 'ycbc111', 'mx555',
              '吃月饼', '中秋快乐', '梦想牛逼', '团团圆圆', '高级房卡', '我是彩蛋18866',
              '国庆快乐', '国庆快乐2', '国庆快乐3', '国庆快乐4', '国庆七天乐12138',
              '与天同庆', '交出太乙，饶你不死！', 'VIP001', '跪谢166'),
}
# Language tables independently match across all three inspected providers.
KNOWN_REJECTIONS = {200130: ('already_redeemed', 'code_already_used'),
                    200150: ('invalid', 'code_not_found'),
                    200230: ('expired', 'code_expired')}
FINAL_STATUSES = frozenset({'confirmed', 'already_redeemed', 'invalid', 'expired', 'acknowledged', 'rejected'})
STOP_STATUSES = frozenset({'in_flight', 'uncertain', 'interrupted', 'unknown'})


class _Invalid(Exception):
    def __init__(self, reason):
        self.reason = reason


def _provider(provider):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise _Invalid('provider_unsupported')


def _id(value):
    if type(value) is int:
        if 1 <= value <= MAX_INT:
            return value
    elif (isinstance(value, str) and len(value) <= 16
          and re.fullmatch(r'[1-9][0-9]*', value) and int(value) <= MAX_INT):
        return int(value)
    raise _Invalid('identity_invalid')


def default_codes(provider):
    """Return an independent copy of this provider's user-supplied seed bank."""
    try:
        _provider(provider)
    except _Invalid as exc:
        raise ValueError(exc.reason) from None
    return list(DEFAULT_CODES[provider])


def redeem_platform_type(provider, platform_type=None):
    """Select an audited client platform profile; mix is not a PLATFORM value."""
    try:
        _provider(provider)
        selected = DEFAULT_PLATFORMS[provider] if platform_type is None else platform_type
        if not isinstance(selected, str) or selected not in PLATFORM_TYPES:
            raise _Invalid('platform_unsupported')
        return selected
    except _Invalid as exc:
        raise ValueError(exc.reason) from None


def _code(value):
    if not isinstance(value, str):
        raise _Invalid('code_invalid')
    if len(value) > MAX_INPUT_CHARS:
        raise _Invalid('code_too_long')
    # Check controls BEFORE trimming, so invisible or embedded newlines are
    # not silently repaired into a different candidate supplied as one item.
    if any(unicodedata.category(ch) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for ch in value):
        raise _Invalid('code_invalid')
    code = value.strip()
    if not code:
        raise _Invalid('code_empty')
    if len(code) > MAX_CODE_CHARS or len(code.encode('utf8')) > MAX_CODE_BYTES:
        raise _Invalid('code_too_long')
    return code


def normalize_codes(codes):
    """Parse one code per line or a list. Preserve case and all punctuation.

    Only outer spaces are removed. Commas, Chinese punctuation and internal
    spaces are not separators; no Unicode normalization or case folding.
    Empty lines are ignored; an empty list is valid for a custom-only bank.
    """
    try:
        if isinstance(codes, str):
            if len(codes) > MAX_INPUT_CHARS:
                raise _Invalid('codes_too_large')
            raw = codes.replace('\r\n', '\n').split('\n')
        elif isinstance(codes, (list, tuple)):
            raw = codes
        else:
            raise _Invalid('codes_invalid')
        if len(raw) > 1000:
            raise _Invalid('codes_too_large')
        if sum(len(item) for item in raw if isinstance(item, str)) > MAX_INPUT_CHARS:
            raise _Invalid('codes_too_large')
        result, seen = [], set()
        for item in raw:
            if isinstance(item, str) and not item.strip():
                # Blank text lines are allowed, but control-only values are
                # still rejected rather than being treated as whitespace.
                if any(unicodedata.category(ch) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for ch in item):
                    raise _Invalid('code_invalid')
                continue
            code = _code(item)
            if code not in seen:
                seen.add(code)
                result.append(code)
            if len(result) > MAX_CODES:
                raise _Invalid('too_many_codes')
        return result
    except _Invalid as exc:
        raise ValueError(exc.reason) from None


def _role(body, provider, expected_role_id, expected_server_id):
    _provider(provider)
    if expected_role_id is None or expected_server_id is None:
        raise _Invalid('expected_identity_missing')
    rid, sid = _id(expected_role_id), _id(expected_server_id)
    if not isinstance(body, Mapping):
        raise _Invalid('role_missing')
    if 'role' in body and 'reward' in body:
        # SyncRewardResp is a delta plus reward, not the follow-up role read.
        raise _Invalid('reward_receipt_not_role_read')
    role = body.get('role', body)
    if not isinstance(role, Mapping):
        raise _Invalid('role_missing')
    for node in (body, role):
        if 'provider' in node and node['provider'] != provider:
            raise _Invalid('provider_mismatch')
    if _id(role.get('roleId')) != rid:
        raise _Invalid('role_changed')
    if _id(role.get('serverId')) != sid:
        raise _Invalid('server_changed')
    return role, str(rid), sid


def _marker(role, code):
    key = 'cdk:' + code + '_0'
    stats = role.get('statistics')
    if stats is None:
        return {'statisticKey': key, 'known': False, 'present': None,
                'value': None, 'redeemed': None}
    if not isinstance(stats, Mapping) or len(stats) > 20000:
        raise _Invalid('statistics_invalid')
    if key not in stats:
        return {'statisticKey': key, 'known': True, 'present': False,
                'value': None, 'redeemed': False}
    value = stats[key]
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise _Invalid('redeem_marker_invalid')
    return {'statisticKey': key, 'known': True, 'present': True,
            'value': value, 'redeemed': value > 0}


def _history(history, provider, rid, sid):
    if history is None:
        return {}
    if not isinstance(history, list) or len(history) > MAX_HISTORY:
        raise _Invalid('history_invalid')
    result = {}
    for row in history:
        if not isinstance(row, Mapping):
            raise _Invalid('history_invalid')
        if (row.get('provider') != provider or _id(row.get('roleId')) != _id(rid)
                or _id(row.get('serverId')) != sid):
            raise _Invalid('history_scope_mismatch')
        code = _code(row.get('code'))
        if code != row.get('code'):
            raise _Invalid('history_invalid')
        status = row.get('status')
        if not isinstance(status, str) or status not in FINAL_STATUSES | STOP_STATUSES:
            raise _Invalid('history_invalid')
        if code in result:
            raise _Invalid('history_ambiguous')
        result[code] = status
    return result


def _before_marker(value, code):
    if (not isinstance(value, Mapping)
            or set(value) != {'statisticKey', 'known', 'present', 'value', 'redeemed'}
            or value.get('statisticKey') != 'cdk:' + code + '_0'
            or type(value.get('known')) is not bool):
        raise _Invalid('action_invalid')
    if value['known'] is False:
        valid = all(value[key] is None for key in ('present', 'value', 'redeemed'))
    elif value['present'] is False:
        valid = value['value'] is None and value['redeemed'] is False
    else:
        valid = (value['present'] is True and type(value['value']) is int
                 and value['value'] == 0 and value['redeemed'] is False)
    if not valid:
        raise _Invalid('action_invalid')
    return value


def plan_redeem_codes(role_body, codes=None, *, provider='cs', expected_role_id=None,
                      expected_server_id=None, platform_type=None, history=None):
    """Return scoped candidate actions; no request, validity guess or retry.

    history is a latest-per-code list of provider/roleId/serverId/code/status.
    Any unresolved entry stops the entire account, including when its code was
    removed from the currently selected bank. Known terminal entries are skipped.
    """
    result = {'provider': provider, 'roleId': None, 'serverId': None,
              'platformType': None, 'codes': [], 'actions': [], 'skipped': [], 'blocked': [],
              'stop': False, 'retryAllowed': False}
    try:
        role, rid, sid = _role(role_body, provider, expected_role_id, expected_server_id)
        result.update(roleId=rid, serverId=sid)
        platform = redeem_platform_type(provider, platform_type)
        bank = normalize_codes(default_codes(provider) if codes is None else codes)
        result.update(platformType=platform, codes=bank)
        previous = _history(history, provider, rid, sid)
        unresolved = [(code, status) for code, status in previous.items() if status in STOP_STATUSES]
        if unresolved:
            result['blocked'] = [{'feature': 'redeem_code', 'code': code,
                                  'reason': 'previous_attempt_unresolved', 'status': status}
                                 for code, status in unresolved]
            result['stop'] = True
            return result
        for code in bank:
            if code in previous:
                result['skipped'].append({'feature': 'redeem_code', 'code': code,
                                          'reason': 'previous_attempt_final', 'status': previous[code]})
                continue
            marker = _marker(role, code)
            if marker['redeemed']:
                result['skipped'].append({'feature': 'redeem_code', 'code': code,
                                          'reason': 'role_marker_already_redeemed', 'status': 'already_redeemed'})
                continue
            result['actions'].append({'feature': 'redeem_code', 'provider': provider,
                'roleId': rid, 'serverId': sid, 'code': code, 'command': REDEEM_COMMAND,
                'params': {'key': code, 'platformType': platform}, 'before': marker,
                'requiresFreshRoleAfter': True, 'requiresInFlightRecordBefore': True,
                'retryAllowed': False})
    except (_Invalid, ValueError) as exc:
        result.update(actions=[], stop=True)
        result['blocked'].append({'feature': 'redeem_code',
                                  'reason': exc.reason if isinstance(exc, _Invalid) else str(exc)})
    return result


def verify_redeem_code(action, role_body, *, provider='cs', expected_role_id=None,
                       expected_server_id=None, platform_type=None):
    """Confirm only a fresh same-role raw-code statistic marker.

    An empty successful ACK, a receipt delta or general asset changes are not
    accepted as this complete role. With unknown initial history, a positive
    marker confirms current redeemed state, not when the reward was obtained.
    """
    result = {'confirmed': False, 'status': 'uncertain', 'reason': 'redeem_state_not_confirmed',
              'continueBatch': False, 'retryAllowed': False, 'assetVerified': False,
              'newlyRedeemed': None}
    try:
        role, rid, sid = _role(role_body, provider, expected_role_id, expected_server_id)
        platform = redeem_platform_type(provider, platform_type)
        if (not isinstance(action, Mapping) or action.get('feature') != 'redeem_code'
                or action.get('command') != REDEEM_COMMAND):
            raise _Invalid('action_unsupported')
        if action.get('provider') != provider:
            raise _Invalid('action_provider_mismatch')
        if _id(action.get('roleId')) != _id(rid):
            raise _Invalid('role_changed')
        if _id(action.get('serverId')) != sid:
            raise _Invalid('server_changed')
        code = _code(action.get('code'))
        if code != action.get('code'):
            raise _Invalid('action_invalid')
        params = action.get('params')
        if (not isinstance(params, Mapping) or set(params) != {'key', 'platformType'}
                or params['key'] != code or params['platformType'] != platform):
            raise _Invalid('action_parameters_changed')
        before = _before_marker(action.get('before'), code)
        marker = _marker(role, code)
        if not marker['known']:
            result['reason'] = 'redeem_state_unknown'
        elif marker['redeemed']:
            result.update(confirmed=True, status='confirmed', reason='redeemed_state_confirmed',
                          continueBatch=True, newlyRedeemed=True if before['known'] else None)
    except (_Invalid, ValueError) as exc:
        result['reason'] = exc.reason if isinstance(exc, _Invalid) else str(exc)
    return result


def classify_redeem_error(error_kind, error_code=None, *, provider='cs', error_message=None):
    """Classify audited CDK rejections; unclassified outcomes stop, never retry.

    Pass the correlated GameError fields from this exact code attempt, never a
    third-party HTTP error. CS's observed outer code 10000 is recognized only
    together with its exact audited message. The generic 200120 message remains
    unclassified; no raw message is copied into the result.
    """
    result = {'confirmed': False, 'status': 'uncertain', 'reason': 'redeem_result_unknown',
              'continueBatch': False, 'retryAllowed': False, 'assetVerified': False,
              'errorCode': error_code if type(error_code) is int else None}
    try:
        _provider(provider)
    except _Invalid as exc:
        result['reason'] = exc.reason
        return result
    if error_kind == 'rejected' and type(error_code) is int:
        if (provider == 'cs' and error_code == 10000 and type(error_message) is str
                and error_message == '该礼包码已兑换过'):
            result.update(status='already_redeemed', reason='code_already_used', continueBatch=True,
                          evidenceSource='server_response_status', requiresFreshRoleAfter=True)
        elif error_code in KNOWN_REJECTIONS:
            status, reason = KNOWN_REJECTIONS[error_code]
            result.update(status=status, reason=reason, continueBatch=True)
        else:
            result.update(status='rejected', reason='rejection_unclassified', continueBatch=True)
    return result


def _receipt_action(action, provider):
    _provider(provider)
    if (not isinstance(action, Mapping) or action.get('feature') != 'redeem_code'
            or action.get('command') != REDEEM_COMMAND):
        raise _Invalid('action_unsupported')
    if action.get('provider') != provider:
        raise _Invalid('action_provider_mismatch')
    rid, sid = _id(action.get('roleId')), _id(action.get('serverId'))
    code = _code(action.get('code'))
    if code != action.get('code'):
        raise _Invalid('action_invalid')
    params = action.get('params')
    if (not isinstance(params, Mapping) or set(params) != {'key', 'platformType'}
            or params['key'] != code or params['platformType'] != redeem_platform_type(provider)):
        raise _Invalid('action_parameters_changed')
    return rid, sid


def _receipt_scope(response, provider, rid, sid):
    nodes = [response]
    if 'role' in response:
        if not isinstance(response['role'], Mapping):
            raise _Invalid('response_role_invalid')
        nodes.append(response['role'])
    for node in nodes:
        if 'provider' in node and node['provider'] != provider:
            raise _Invalid('response_provider_mismatch')
        if 'roleId' in node and _id(node['roleId']) != rid:
            raise _Invalid('response_role_changed')
        if 'serverId' in node and _id(node['serverId']) != sid:
            raise _Invalid('response_server_changed')


def _reward_rows(rows):
    # GDRewardData's audited constructor defaults all four numeric fields to
    # zero. Restore only omitted itemId/ext; explicit malformed values stay
    # invalid. Type/value must be explicit and positive as receipt evidence.
    if type(rows) is not list or not 1 <= len(rows) <= MAX_REWARD_ROWS:
        raise _Invalid('reward_receipt_invalid')
    for row in rows:
        if (not isinstance(row, Mapping) or not {'type', 'value'} <= set(row)
                or not set(row) <= {'type', 'itemId', 'value', 'ext'}):
            raise _Invalid('reward_receipt_invalid')
        item_id, ext = row.get('itemId', 0), row.get('ext', 0)
        if (type(row['type']) is not int or not 1 <= row['type'] <= MAX_INT
                or type(item_id) is not int or not 0 <= item_id <= MAX_INT
                or type(row['value']) is not int or not 1 <= row['value'] <= MAX_COUNT
                or type(ext) is not int or not 0 <= ext <= MAX_INT):
            raise _Invalid('reward_receipt_invalid')


def classify_redeem_response(action, response, *, provider):
    """Classify only the correlated body returned for this exact planned write.

    The transport/caller must correlate the response to the awaited action and
    obtain a fresh same-role/server read before recording a terminal receipt.
    This function cannot establish freshness, credit assets, confirm a CDK role
    marker, or accept unsolicited notifications. Empty ACKs remain uncertain.
    The selected platform is the provider's default audited client profile.
    """
    result = {'confirmed': False, 'status': 'uncertain', 'reason': 'redeem_response_unclassified',
              'continueBatch': False, 'retryAllowed': False, 'assetVerified': False,
              'newlyRedeemed': None, 'evidenceSource': None, 'requiresFreshRoleAfter': True}
    try:
        rid, sid = _receipt_action(action, provider)
        allowed = {'role', 'reward', 'code', 'status', 'msg', 'provider', 'roleId', 'serverId'}
        # Dream 628's correlated CDK success includes an empty payCenter
        # sidecar. It is not reward/balance evidence. Only this observed empty
        # shape is accepted; nonempty or cross-provider variants stay unknown.
        if provider == 'dream':
            allowed.add('payCenter')
        if not isinstance(response, Mapping) or not set(response) <= allowed:
            raise _Invalid('response_shape_invalid')
        if 'payCenter' in response and (type(response['payCenter']) is not dict or response['payCenter']):
            raise _Invalid('response_pay_center_invalid')
        _receipt_scope(response, provider, rid, sid)
        if 'code' in response and (type(response['code']) is not int or response['code'] != 0):
            raise _Invalid('response_code_not_success')
        if 'status' in response and (type(response['status']) is not str or response['status'] != 'done'):
            raise _Invalid('response_status_unclassified')
        if 'msg' in response and (type(response['msg']) is not str or len(response['msg']) > 512):
            raise _Invalid('response_message_invalid')
        if (provider == 'dream' and set(response) - {'payCenter'} == {'code', 'status', 'msg', 'reward'}
                and type(response['code']) is int and response['code'] == 0
                and response['status'] == 'done' and response['msg'] == '该兑换码已领取，奖励已到账'
                and type(response['reward']) is list and not response['reward']):
            result.update(status='already_redeemed', reason='server_already_redeemed_response',
                          continueBatch=True, evidenceSource='server_response_status')
            return result
        _reward_rows(response.get('reward'))
        result.update(status='acknowledged', reason='server_reward_receipt_received',
                      continueBatch=True, evidenceSource='server_reward_receipt')
    except (_Invalid, ValueError) as exc:
        result['reason'] = exc.reason if isinstance(exc, _Invalid) else str(exc)
    return result
