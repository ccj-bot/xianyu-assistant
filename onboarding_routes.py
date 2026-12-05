"""Small HTTP adapter for the account-onboarding service.

The application owns authentication/host protection and decides how a verified
session is persisted. This module only validates request shapes and delegates.
"""
from __future__ import annotations

from aiohttp import web

from onboarding_service import OnboardingService, PROVIDERS
from storage import validate_account_metadata


def _body(data):
    if type(data) is not dict:
        raise ValueError('请求参数必须是 JSON 对象')
    return data


def _provider(data):
    value = data.get('provider')
    if not isinstance(value, str) or value not in PROVIDERS:
        raise ValueError('请选择已支持的游戏类型')
    return value


def _selection(data):
    return {internal: None if data.get(public) in (None, '') else data[public]
            for public, internal in (('ticket', 'ticket'), ('code', 'code'), ('zoneId', 'zone_id'),
                                     ('regionId', 'region_id'), ('serverId', 'server_id'), ('roleId', 'role_id'))}


def mount_onboarding_routes(app, service: OnboardingService, register_login):
    """Mount onboarding routes and return the handler map for offline tests.

    ``await register_login(label, group, credentials, provider)`` is the
    application's existing verification/persistence callback. The service
    prepares a selected existing-role session; that callback must perform the
    read-only game probe before saving it as verified.
    """
    if not isinstance(service, OnboardingService):
        raise TypeError('service must be OnboardingService')
    if not callable(register_login):
        raise TypeError('register_login must be callable')

    async def capabilities(request):
        provider = request.query.get('provider')
        if provider is None:
            return web.json_response({'providers': [service.capabilities(name) for name in sorted(PROVIDERS)]})
        return web.json_response(service.capabilities(provider))

    async def captcha(request):
        data = _body(await request.json())
        return web.json_response(await service.captcha(_provider(data)))

    async def register(request):
        data = _body(await request.json())
        provider = _provider(data)
        required = {'provider', 'username', 'password', 'confirmPassword', 'ticket', 'code', 'agentCode'}
        if set(data) - (required | {'requestId'}) or not required.issubset(data):
            raise ValueError('注册参数不完整')
        return web.json_response(await service.register(provider, data['username'], data['password'],
            data['confirmPassword'], data['ticket'], data['code'], data['agentCode'], data.get('requestId')))

    async def roles(request):
        data = _body(await request.json())
        provider = _provider(data)
        for key in ('username', 'password'):
            if key not in data:
                raise ValueError('请填写账号和密码')
        result = await service.discover_roles(provider, data['username'], data['password'], **_selection(data))
        return web.json_response({'provider': provider, **result})

    async def login(request):
        data = _body(await request.json())
        provider = _provider(data)
        label, group = validate_account_metadata(data.get('label'), data.get('group', '默认分组'))
        for key in ('username', 'password'):
            if key not in data:
                raise ValueError('请填写账号和密码')
        credentials = await service.login(provider, data['username'], data['password'], **_selection(data))
        result = await register_login(label, group, credentials, provider)
        if provider=='dream' and 'store' in app:
            from dream_farm import save_login
            save_login(app['store'],result['id'],data['username'],data['password'],data['regionId'])
        return web.json_response(result)

    handlers = {'capabilities': capabilities, 'captcha': captcha, 'register': register,
                'roles': roles, 'login': login}
    app.router.add_get('/api/onboarding/capabilities', capabilities)
    app.router.add_post('/api/onboarding/captcha', captcha)
    app.router.add_post('/api/onboarding/register', register)
    app.router.add_post('/api/onboarding/roles', roles)
    app.router.add_post('/api/onboarding/login', login)
    return handlers
