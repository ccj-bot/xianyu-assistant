"""Reuse confirmed farming logins for new region roles, without new signups."""
import json
from storage import protect


def prepare_reuse(store, batch, slots):
    if not batch.get('reuseExistingLogins'):
        return False
    slot = next((s for s in slots if s['phase'] == 'prepared'), None)
    if slot is None:
        return False
    rows = store.rows("""SELECT a.id,a.game,a.label,a.summary,s.secret FROM accounts a
        JOIN dream_farm_secrets s ON s.account_id=a.id
        JOIN settings f ON f.key='dreamFarm:'||a.id ORDER BY a.label,a.id""")
    logins = []
    used = {s['username'] for s in slots if s['phase'] != 'prepared'}
    for row in rows:
        if row['game'] != '梦想':
            continue
        login = json.loads(protect(row['secret'], decrypt=True))
        summary = json.loads(row['summary'])
        if int(summary.get('serverId', 0)) == batch['regionId']:
            used.add(login['username'])
        logins.append((row['id'], login))
    for source, login in logins:
        if login['username'] in used:
            continue
        slot.update(username=login['username'], password=login['password'],
                    phase='registered', reuseSourceId=source)
        return True
    return False


def next_slot(slots):
    # Already registered identities can proceed while new signups cool down.
    pending = [s for s in slots if s['phase'] != 'managed']
    return next((s for s in pending if s['phase'] in ('registered', 'onboarded')),
                pending[0] if pending else None)


def can_advance_during_cooldown(batch):
    return bool(batch.get('reuseExistingLogins') or any(
        s.get('phase') in ('registered', 'onboarded') for s in batch.get('slots', [])))
