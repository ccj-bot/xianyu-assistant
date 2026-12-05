"""SQLite state and Windows machine-bound credential encryption.

The deployment ACL is required: only the owner, Local Service, SYSTEM and
Administrators may read the service directory. No game secret is returned by API.
"""
from __future__ import annotations
import ctypes
from ctypes import wintypes
from collections.abc import Mapping
from copy import deepcopy
import datetime as dt
import hashlib
import ipaddress
import json
from pathlib import Path
import sqlite3
import unicodedata
import uuid
from urllib.parse import urlsplit


PROVIDERS = {'创世': 'cs', '无双': 'wushuang', '梦想': 'dream','巅峰':'dianfeng'}
ACCOUNT_METADATA_PREFIX = 'accountMetadata:'


def validate_account_metadata(label, group):
    """Return trimmed display fields without coercing other value types.

    Reject controls, invisible formatting and line separators before trimming;
    surrounding ordinary whitespace does not permit a hidden newline or tab.
    """
    result = []
    for value, name, maximum in ((label, '账号备注', 80), (group, '分组', 50)):
        if not isinstance(value, str):
            raise ValueError(name + '必须是非空字符串')
        if any(unicodedata.category(char) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp')
               for char in value):
            raise ValueError(name + '不能包含控制字符')
        value = value.strip()
        if not value:
            raise ValueError(name + '不能为空')
        if len(value) > maximum:
            raise ValueError(name + '不能超过 ' + str(maximum) + ' 个字符')
        result.append(value)
    return tuple(result)


def _identity_id(value, *, optional=False):
    if optional and value in (None, ''):
        return None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('角色身份或区服 ID 无效')
    text = str(value)
    if not text.isascii() or not text.isdecimal() or not 0 < int(text) < 2 ** 63:
        raise ValueError('角色身份或区服 ID 无效')
    return str(int(text))


def account_origin(value):
    """Pure local origin normalization; no token, path, DNS or network access."""
    try:
        if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
            raise ValueError()
        parts = urlsplit(value)
        if parts.scheme not in ('ws', 'wss') or not parts.hostname or parts.username or parts.password:
            raise ValueError()
        host = parts.hostname.rstrip('.').lower()
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            host = host.encode('idna').decode('ascii')
        port = parts.port
        if port is None:
            port = 443 if parts.scheme == 'wss' else 80
        if not host or not 0 < port < 65536:
            raise ValueError()
    except (ValueError, TypeError, UnicodeError):
        raise ValueError('角色连接地址无效') from None
    return parts.scheme, host, port


def verified_identity(game, credentials, summary):
    """Caller must supply a role summary from its completed real role query."""
    if game not in PROVIDERS or not isinstance(credentials, Mapping) or not isinstance(summary, Mapping):
        raise ValueError('已验证角色信息无效')
    provider = credentials.get('sessionProvider') or PROVIDERS[game]
    if provider != PROVIDERS[game] or summary.get('sessionProvider', provider) != provider:
        raise ValueError('游戏类型与已验证角色信息不一致')
    role_id = _identity_id(summary.get('roleId'))
    observed_server = _identity_id(summary.get('serverId'), optional=True)
    session_server = _identity_id(credentials.get('serverId'), optional=True)
    if observed_server is not None and session_server is not None and observed_server != session_server:
        raise ValueError('已验证角色区服与登录区服不一致')
    return provider, account_origin(credentials.get('url')), observed_server or session_server, role_id


def _verified_fingerprint(identity):
    raw = json.dumps(identity, ensure_ascii=True, separators=(',', ':')).encode()
    return 'verified:' + hashlib.sha256(raw).hexdigest()


def _reject_password_fields(value):
    pending = [value]
    seen = set()
    while pending:
        item = pending.pop()
        if isinstance(item, Mapping):
            if id(item) in seen:
                continue
            seen.add(id(item))
            if any(str(key).lower() in ('password', 'passwd', 'pwd') for key in item):
                raise ValueError('会话和角色摘要不能保存原始密码')
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            if id(item) in seen:
                continue
            seen.add(id(item))
            pending.extend(item)


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


class Blob(ctypes.Structure):
    _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]


def protect(data: bytes, decrypt=False) -> bytes:
    buffer = ctypes.create_string_buffer(data)
    incoming = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    outgoing = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    name = 'CryptUnprotectData' if decrypt else 'CryptProtectData'
    call = getattr(crypt, name)
    call.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                     ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                     ctypes.POINTER(Blob)]
    call.restype = wintypes.BOOL
    # CRYPTPROTECT_UI_FORBIDDEN | CRYPTPROTECT_LOCAL_MACHINE (encryption only).
    if not call(ctypes.byref(incoming), None, None, None, None,
                1 if decrypt else 5, ctypes.byref(outgoing)):
        raise OSError('Windows credential protection failed')
    try:
        return ctypes.string_at(outgoing.data, outgoing.size)
    finally:
        kernel.LocalFree(outgoing.data)


class Store:
    def __init__(self, folder):
        folder = Path(folder)
        folder.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(folder / 'assistant.sqlite3')
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS accounts (
          id TEXT PRIMARY KEY, label TEXT NOT NULL, game TEXT NOT NULL,
          group_name TEXT NOT NULL, secret BLOB NOT NULL,
          state TEXT NOT NULL DEFAULT 'awaiting', summary TEXT NOT NULL DEFAULT '{}',
          checked_at TEXT, fingerprint TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS jobs (
          id TEXT PRIMARY KEY, action TEXT NOT NULL, state TEXT NOT NULL,
          control TEXT NOT NULL DEFAULT 'run', created_at TEXT NOT NULL, finished_at TEXT
        );
        CREATE TABLE IF NOT EXISTS items (
          job_id TEXT NOT NULL, account_id TEXT NOT NULL,
          state TEXT NOT NULL, step TEXT NOT NULL DEFAULT '',
          note TEXT NOT NULL DEFAULT '', PRIMARY KEY(job_id, account_id)
        );
        CREATE TABLE IF NOT EXISTS events (
          id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, account_id TEXT,
          at TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        ''')
        if 'background' not in {r['name'] for r in self.db.execute('PRAGMA table_info(jobs)')}:
            self.db.execute('ALTER TABLE jobs ADD COLUMN background INTEGER NOT NULL DEFAULT 0')
        self.db.execute('CREATE INDEX IF NOT EXISTS items_account_state ON items(account_id,state)')
        self.db.execute('CREATE INDEX IF NOT EXISTS jobs_state_created ON jobs(state,created_at)')
        self.db.execute('CREATE INDEX IF NOT EXISTS events_account_id ON events(account_id,id)')
        self.db.execute("UPDATE jobs SET state='interrupted',finished_at=? WHERE state IN ('queued','running','paused')", (now(),))
        self.db.execute("UPDATE items SET state='interrupted',note='服务重启，结果待核实；未自动重发' WHERE state IN ('queued','running','paused')")
        self.db.commit()

    def execute(self, sql, args=()):
        result = self.db.execute(sql, args)
        self.db.commit()
        return result

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql,args).fetchall()]

    def accounts(self):
        rows = self.rows('SELECT id,label,game,group_name,state,summary,checked_at FROM accounts ORDER BY game,group_name,label')
        for row in rows:
            row['summary'] = json.loads(row['summary'])
        return rows

    def account(self, account_id):
        row = self.db.execute('SELECT * FROM accounts WHERE id=?',(account_id,)).fetchone()
        if not row:
            raise ValueError('账号不存在')
        result = dict(row)
        result['credentials'] = json.loads(protect(row['secret'], decrypt=True))
        result.pop('secret')
        result['summary'] = json.loads(row['summary'])
        return result

    def update_account_metadata(self, account_id, label, group):
        """Atomically edit display fields, including while this role is busy.

        The marker belongs to this account ID and must be deleted with the
        account. No credentials are decrypted or returned by this operation.
        """
        label, group = validate_account_metadata(label, group)
        if not isinstance(account_id, str) or not account_id:
            raise ValueError('账号不存在')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            changed = self.db.execute('UPDATE accounts SET label=?,group_name=? WHERE id=?',
                                      (label, group, account_id))
            if changed.rowcount != 1:
                raise ValueError('账号不存在')
            self.db.execute('INSERT INTO settings(key,value) VALUES(?,?) '
                            'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (ACCOUNT_METADATA_PREFIX + account_id, 'true'))
            row = self.db.execute('SELECT id,label,game,group_name,state,summary,checked_at '
                                  'FROM accounts WHERE id=?', (account_id,)).fetchone()
            result = dict(row)
            result['summary'] = json.loads(row['summary'])
        return result

    def update_account_groups(self, account_ids, group):
        """Move several existing accounts to one display group atomically."""
        if (not isinstance(account_ids, list) or not account_ids
                or any(not isinstance(value, str) or not value for value in account_ids)
                or len(set(account_ids)) != len(account_ids)):
            raise ValueError('请选择要分组的账号')
        _, group = validate_account_metadata('占位备注', group)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            marks = ','.join('?' for _ in account_ids)
            rows = self.db.execute('SELECT id FROM accounts WHERE id IN (' + marks + ')', account_ids).fetchall()
            if len(rows) != len(account_ids):
                raise ValueError('所选账号中含有不存在的记录')
            self.db.execute('UPDATE accounts SET group_name=? WHERE id IN (' + marks + ')', [group, *account_ids])
            for account_id in account_ids:
                self.db.execute('INSERT INTO settings(key,value) VALUES(?,?) '
                                'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                                (ACCOUNT_METADATA_PREFIX + account_id, 'true'))
            result = self.rows('SELECT id,label,game,group_name,state,summary,checked_at FROM accounts '
                               'WHERE id IN (' + marks + ') ORDER BY game,group_name,label', account_ids)
            for row in result: row['summary'] = json.loads(row['summary'])
            return result

    def _preserve_edited_metadata(self, account_id, label, group):
        if self.setting(ACCOUNT_METADATA_PREFIX + account_id) is True:
            row = self.db.execute('SELECT label,group_name FROM accounts WHERE id=?',
                                  (account_id,)).fetchone()
            if row:
                return row['label'], row['group_name']
        return label, group

    def save_account(self, label, game, group, credentials, fingerprint):
        label, group = validate_account_metadata(label, group)
        secret = protect(json.dumps(credentials, ensure_ascii=False).encode())
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            existing = self.db.execute('SELECT id,game FROM accounts WHERE fingerprint=?',(fingerprint,)).fetchone()
            if existing and existing['game'] != game:
                raise ValueError('此角色已由其他游戏端接入，请核对游戏服和连接地址')
            account_id = existing['id'] if existing else uuid.uuid4().hex
            if self.busy(account_id):
                raise ValueError('此账号正在任务中，请先停止任务')
            if existing:
                label, group = self._preserve_edited_metadata(account_id, label, group)
            self.db.execute('''INSERT INTO accounts(id,label,game,group_name,secret,fingerprint)
                VALUES(?,?,?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET label=excluded.label,
                group_name=excluded.group_name,secret=excluded.secret,state='awaiting',summary='{}',checked_at=NULL''',
                (account_id,label,game,group,secret,fingerprint))
        return account_id

    def save_verified_account(self, label, game, group, credentials, summary):
        """Upsert one verified role while preserving its ID and all history.

        Token fingerprints are provisional. Only a caller's completed role
        query supplies this identity; several matching legacy aliases are an
        explicit conflict, never an invitation to merge their task histories.
        """
        label, group = validate_account_metadata(label, group)
        _reject_password_fields(credentials)
        _reject_password_fields(summary)
        identity = verified_identity(game, credentials, summary)
        incoming = deepcopy(dict(credentials))
        observed = deepcopy(dict(summary))
        fingerprint = _verified_fingerprint(identity)
        # BEGIN IMMEDIATE also serializes two normal logins using separate
        # SQLite connections. Matching, busy checks and update are one unit.
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            rows = self.db.execute('SELECT id,game,secret,summary,fingerprint FROM accounts '
                                   'WHERE game=? OR fingerprint=?', (game, fingerprint)).fetchall()
            matches = {}
            for row in rows:
                if row['fingerprint'] == fingerprint:
                    if row['game'] != game:
                        raise ValueError('已有角色记录的游戏类型不一致')
                    matches[row['id']] = identity
                try:
                    old_summary = json.loads(row['summary'])
                    if _identity_id(old_summary.get('roleId')) != identity[3]:
                        continue
                except (ValueError, TypeError, AttributeError):
                    continue
                try:
                    old_credentials = json.loads(protect(row['secret'], decrypt=True))
                    old = verified_identity(row['game'], old_credentials, old_summary)
                except (ValueError, TypeError, AttributeError, OSError):
                    raise ValueError('已有同角色记录的身份信息不完整，请先核对') from None
                if old[0:2] != identity[0:2] or old[3] != identity[3]:
                    continue
                if old[2] is not None and identity[2] is not None and old[2] != identity[2]:
                    continue
                matches[row['id']] = old
            if any(self.busy(account_id) for account_id in matches):
                raise ValueError('此角色已有任务，请先停止同角色的所有任务')
            if len(matches) > 1:
                raise ValueError('此角色已有多个接入记录，请先核对重复账号；历史记录未合并')
            if matches:
                account_id, previous = next(iter(matches.items()))
                label, group = self._preserve_edited_metadata(account_id, label, group)
                if identity[2] is None and previous[2] is not None:
                    identity = identity[:2] + (previous[2], identity[3])
            else:
                account_id = uuid.uuid4().hex
            incoming['sessionProvider'] = observed['sessionProvider'] = identity[0]
            observed['roleId'] = identity[3]
            if identity[2] is not None:
                incoming['serverId'] = observed['serverId'] = int(identity[2])
            fingerprint = _verified_fingerprint(identity)
            secret = protect(json.dumps(incoming, ensure_ascii=False).encode())
            encoded_summary = json.dumps(observed, ensure_ascii=False)
            if matches:
                self.db.execute('UPDATE accounts SET label=?,game=?,group_name=?,secret=?,state=?,summary=?,'
                                'checked_at=?,fingerprint=? WHERE id=?',
                                (label,game,group,secret,'verified',encoded_summary,now(),fingerprint,account_id))
            else:
                self.db.execute('INSERT INTO accounts(id,label,game,group_name,secret,state,summary,checked_at,fingerprint) '
                                'VALUES(?,?,?,?,?,?,?,?,?)',
                                (account_id,label,game,group,secret,'verified',encoded_summary,now(),fingerprint))
        return account_id

    def busy(self, account_id):
        return bool(self.db.execute("SELECT 1 FROM items JOIN jobs ON jobs.id=items.job_id WHERE account_id=? AND jobs.state IN ('queued','running','paused')",(account_id,)).fetchone())

    def mark_account(self, account_id, state, summary=None):
        if summary is None:
            self.execute('UPDATE accounts SET state=?,checked_at=? WHERE id=?',(state,now(),account_id))
        else:
            self.execute('UPDATE accounts SET state=?,summary=?,checked_at=? WHERE id=?',
                         (state,json.dumps(summary,ensure_ascii=False),now(),account_id))

    def update_session(self, account_id, credentials):
        """Keep a successfully verified refreshed token on its existing account."""
        _reject_password_fields(credentials)
        account=self.account(account_id)
        old=verified_identity(account['game'],account['credentials'],account['summary'])
        new=verified_identity(account['game'],credentials,account['summary'])
        if old!=new:raise ValueError('刷新会话与当前账号角色不一致')
        secret=protect(json.dumps(credentials,ensure_ascii=False).encode())
        self.execute('UPDATE accounts SET secret=? WHERE id=?',(secret,account_id))

    def log(self, job_id, account_id, message, level='info'):
        # Callers use controlled messages, never exception text or response bodies.
        self.execute('INSERT INTO events(job_id,account_id,at,level,message) VALUES(?,?,?,?,?)',
                     (job_id,account_id,now(),level,message))
        self.execute('DELETE FROM events WHERE id < (SELECT COALESCE(MAX(id),0)-5000 FROM events)')

    def setting(self, key, default=None):
        row = self.db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
        return json.loads(row['value']) if row else default

    def set_setting(self,key,value):
        self.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (key,json.dumps(value,ensure_ascii=False)))
