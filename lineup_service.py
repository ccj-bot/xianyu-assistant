"""Account-bound local previews; this service never opens a game client."""
from collections.abc import Mapping

from lineup_state import PROVIDERS as LINEUP_PROVIDERS, preview_from_lineup
from storage import PROVIDERS
from lineup_compare import compare_lineups


def _matches_account(binding, account):
    if not isinstance(binding, Mapping):
        return False
    provider = PROVIDERS.get(account['game'])
    summary = account['summary']
    return (
        provider in LINEUP_PROVIDERS
        and summary.get('sessionProvider', provider) == provider
        and binding.get('sessionProvider') == provider
        and summary.get('roleId') is not None
        and str(binding.get('roleId')) == str(summary['roleId'])
        and binding.get('serverId') is not None
        and summary.get('serverId') is not None
        and str(binding['serverId']) == str(summary['serverId'])
    )


def valid_previews(store, account):
    """Hide stale identities without decrypting any session."""
    previews = store.setting('lineupPreview:' + account['id'], {})
    if not isinstance(previews, Mapping):
        return {}
    result = {}
    for key in ('1', '2', '3', '4', '5'):
        preview = previews.get(key)
        if (isinstance(preview, Mapping)
                and preview.get('accountId') == account['id']
                and _matches_account(preview.get('binding'), account)):
            result[key] = preview
    return result


def _bound_lineup(store, account_id):
    if not isinstance(account_id, str) or not account_id:
        raise ValueError('请指定账号')
    account = next((row for row in store.accounts() if row['id'] == account_id), None)
    if account is None:
        raise ValueError('账号不存在')
    if account['state'] != 'verified':
        raise ValueError('请先验证账号连接')
    assets = store.setting('assets:' + account_id)
    lineup = assets.get('lineup') if isinstance(assets, Mapping) else None
    if not isinstance(lineup, Mapping):
        raise ValueError('请先读取该账号的装备与背包状态')
    if (lineup.get('provider') != PROVIDERS.get(account['game'])
            or not _matches_account(lineup.get('binding'), account)):
        raise ValueError('阵容快照与当前角色或区服不一致，请重新读取')
    return account, lineup


def lineup_view(store, account_id):
    account, lineup = _bound_lineup(store, account_id)
    return {'accountId': account_id, 'binding': lineup['binding'], 'lineup': lineup,
            'previews': valid_previews(store, account)}


def save_lineup_preview(store, account_id, *, name, index):
    account, lineup = _bound_lineup(store, account_id)
    result = preview_from_lineup(lineup, account_id=account_id, name=name, index=index)
    previews = valid_previews(store, account)
    previews[str(result['index'])] = result
    store.set_setting('lineupPreview:' + account_id, previews)
    store.log(None, account_id, '已保存当前阵容的本地预览；未调用游戏写入接口')
    return result


def _preview(store, account, index):
    if type(index) is not int or not 1 <= index <= 5:
        raise ValueError('阵容编号需为1到5')
    preview = valid_previews(store, account).get(str(index))
    if preview is None:
        raise ValueError('此编号尚未保存当前角色的本地预览')
    return preview


def compare_lineup_preview(store, account_id, *, index):
    account, lineup = _bound_lineup(store, account_id)
    preview = _preview(store, account, index)
    return {'accountId': account_id, 'index': index, 'preview': preview,
            'comparison': compare_lineups(lineup, preview)}


def delete_lineup_preview(store, account_id, *, index):
    """Delete one currently bound preview, without decrypting credentials."""
    account, _ = _bound_lineup(store, account_id)
    _preview(store, account, index)
    # Preserve other local records, including stale identities hidden by the
    # public view. The requested record alone has been authoritatively checked.
    previews = dict(store.setting('lineupPreview:' + account_id, {}))
    del previews[str(index)]
    store.set_setting('lineupPreview:' + account_id, previews)
    store.log(None, account_id, '已删除一套本地阵容预览；未调用游戏写入接口')
    return {'accountId': account_id, 'index': index, 'deleted': True,
            'previews': valid_previews(store, account)}
