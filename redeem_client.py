"""Transport restricted to own-role reads and the audited CDK command only."""
from collections.abc import Mapping

from dream_session import DreamClient
from dianfeng_login import DianfengClient
from game_client import GameClient, GameError
from redeem_codes import REDEEM_COMMAND, normalize_codes, redeem_platform_type

COMMANDS = frozenset({'role_getroleinfo', REDEEM_COMMAND})
# Observed on this private server's outer SyncRewardResp. Never retain free-form
# server error text: it can contain account data or unrelated response content.
_ALREADY_REDEEMED_MESSAGES = frozenset({'该礼包码已兑换过'})


def _provider(credentials):
    if not isinstance(credentials, Mapping):
        raise GameError('protocol')
    provider = credentials.get('sessionProvider')
    if provider is None or provider == '':
        return 'cs'
    if not isinstance(provider, str) or provider not in ('cs', 'wushuang', 'dream', 'dianfeng'):
        raise GameError('unsupported')
    return provider


async def _request(client, command, params):
    client._clear_redeem_response()
    if command == 'role_getroleinfo':
        # Lazy import allows SessionHub to adopt this factory without a cycle.
        from session_hub import SessionHub
        expected = SessionHub().role_params(client.credentials)
        if params is not None and (type(params) is not dict or set(params) != set(expected)
                or any(type(params[key]) is not type(value) or params[key] != value
                       for key, value in expected.items())):
            raise GameError('unsupported_parameters')
        base = (DianfengClient if _provider(client.credentials)=='dianfeng' else
                DreamClient if _provider(client.credentials) == 'dream' else GameClient)
        try:
            return await base.request(client, command, expected)
        except GameError as exc:
            exc.__dict__.pop('redeem_message', None)
            raise
    if not isinstance(command, str) or command not in COMMANDS:
        raise GameError('unsupported')
    if type(params) is not dict or set(params) != {'key', 'platformType'}:
        raise GameError('unsupported_parameters')
    try:
        codes = normalize_codes([params['key']])
    except ValueError:
        raise GameError('unsupported_parameters') from None
    if (len(codes) != 1 or codes[0] != params['key']
            or params['platformType'] != client.redeem_platform_type):
        raise GameError('unsupported_parameters')
    request_seq = client.seq + 1
    client._redeem_response_seq = request_seq
    try:
        return await GameClient.request(client, command, params)
    except GameError as exc:
        exc.__dict__.pop('redeem_message', None)
        if (exc.kind == 'rejected' and exc.code == 10000
                and client._redeem_response_seq == request_seq
                and client._redeem_response_message in _ALREADY_REDEEMED_MESSAGES):
            exc.redeem_message = client._redeem_response_message
        raise
    except Exception:
        # A raw socket/OSError after beginning the write is not a known reject.
        raise GameError('uncertain') from None
    finally:
        if client._redeem_response_seq == request_seq:
            client._clear_redeem_response()


class _RedeemMixin:
    allowed_commands = COMMANDS
    _dream = False

    def __init__(self, credentials, *, platform_type=None, **kwargs):
        provider = _provider(credentials)
        if (provider == 'dream') != self._dream:
            raise GameError('unsupported')
        try:
            self.redeem_platform_type = redeem_platform_type(provider, platform_type)
        except ValueError:
            raise GameError('unsupported_parameters') from None
        self._clear_redeem_response()
        super().__init__(credentials, **kwargs)

    def _clear_redeem_response(self):
        self._redeem_response_seq = None
        self._redeem_response_message = None

    def on_message(self, command, body, envelope):
        # A shared reply name is normal. Only resp/seq binds it to our CDK
        # request; broadcasts, role reads and other pending replies cannot.
        try:
            target = self._redeem_response_seq
            if type(target) is not int or not isinstance(envelope, Mapping):
                return
            response_seq = envelope.get('resp')
            error_code = envelope.get('code')
            if (type(response_seq) is not int or response_seq != target
                    or type(error_code) is not int or error_code != 10000):
                return
            message = envelope.get('error')
            if type(message) is str and message in _ALREADY_REDEEMED_MESSAGES:
                self._redeem_response_message = message
        except Exception:
            # This reader hook must not leak server objects or break the reader.
            return

    async def request(self, command, params=None):
        return await _request(self, command, params)


class RedeemClient(_RedeemMixin, GameClient):
    pass


class DreamRedeemClient(_RedeemMixin, DreamClient):
    _dream = True


class DianfengRedeemClient(_RedeemMixin, DianfengClient):
    pass


def redeem_client(credentials, *, platform_type=None):
    provider = _provider(credentials)
    cls = DianfengRedeemClient if provider=='dianfeng' else DreamRedeemClient if provider == 'dream' else RedeemClient
    return cls(credentials, platform_type=platform_type)
