"""Pure definitions for the Runner's registered executable task entry points.

Registration means a task can be submitted for these providers, not that every
feature inside it is eligible or live-verified. Runtime role/config/state checks
remain authoritative. This module imports no client, database or scheduler.

Concurrency is shared by concurrency_group, not allocated independently per
task. A slot counts an active account task; it is not a connection or thread.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType


PROVIDER_NAMES = MappingProxyType({'cs': '创世', 'wushuang': '无双', 'dream': '梦想','dianfeng':'巅峰'})
CONCURRENCY_LIMITS = MappingProxyType({'normal': 3, 'salt': 32, 'cultivation': 6, 'native': 1})
_ALL_PROVIDERS = ('cs','wushuang','dream')
_DAILY_PROVIDERS=(*_ALL_PROVIDERS,'dianfeng')
_BATTLE_PROVIDERS = ('cs', 'wushuang')
_PROGRESSION_PROVIDERS = ('cs', 'wushuang', 'dream')


@dataclass(frozen=True, slots=True)
class TaskSpec:
    action: str
    title: str
    providers: tuple[str, ...]
    concurrency: int
    client_kind: str
    concurrency_group: str
    max_accounts: int
    requires_verified: bool
    description: str


_TASKS = (
    TaskSpec(action='dream_research',title='功法号俱乐部科技',providers=('dream',),concurrency=3,client_kind='dream_flow',concurrency_group='normal',max_accounts=200,requires_verified=True,description='按当前库存补俱乐部肉盾科技。'),
    TaskSpec(action='dream_support',title='功法号过关补强',providers=('dream',),concurrency=3,client_kind='dream_flow',concurrency_group='normal',max_accounts=200,requires_verified=True,description='补太史慈、四圣和玩具，缺材料跳过对应步骤。'),
    TaskSpec(action='dream_legacy_gifts',title='功法号残卷礼包',providers=('dream',),concurrency=CONCURRENCY_LIMITS['cultivation'],client_kind='dream_flow',concurrency_group='cultivation',max_accounts=200,requires_verified=True,description='真实过8000关后用游戏积分购买最多两份残卷礼包；保留购买回执。'),
    TaskSpec(action='dream_native_mainline',title='服务器原生推关',providers=('dream',),concurrency=1,client_kind='dream_native',concurrency_group='native',max_accounts=200,requires_verified=True,description='服务器运行游戏原生客户端战斗，按真实角色关卡确认结果。'),
    TaskSpec(action='growth_read', title='战斗养成状态', providers=('cs','wushuang','dianfeng'),
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='growth', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='读取装备、宠物、玩具、武将星级、鱼灵和两类洗练状态，不消耗材料。'),
    TaskSpec(action='growth_run', title='战斗养成', providers=('cs','wushuang','dianfeng'),
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='growth', concurrency_group='normal',
        max_accounts=1, requires_verified=True,
        description='按单号明确目标和次数执行养成；保留锁定词条，命中停止，可选自动锁定；鱼灵候选单独应用，不购买材料。'),
    TaskSpec(
        action='probe', title='连接验证', providers=tuple(PROVIDER_NAMES),
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='normal', concurrency_group='normal',
        max_accounts=200, requires_verified=False,
        description='读取当前端的真实角色信息，核对账号角色和区服。'),
    TaskSpec(
        action='daily', title='基础领奖', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='daily', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='邮件附件、挂机奖励和俱乐部签到试运行；逐项保留成功或拒绝结果。'),
    TaskSpec(
        action='daily_rewards_read', title='福利状态', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='rewards', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='读取签到、已拥有卡福利与日周任务档位，不领取奖励。'),
    TaskSpec(
        action='daily_rewards', title='签到与卡福利', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='rewards', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='领取充值页明确待领的签到及尊享特权卡福利，逐号核对权益并复读确认；缺少当前配表时任务积分和日周档位阻断，卡福利独立检查当前配置或已核实规则。'),
    TaskSpec(
        action='daily_workflow', title='日常清单', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='normal', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='按每号清单执行基础领奖、签到卡福利、可选库存/资产同步、战斗状态读取及周活动；每端独立校验，结果未知停止，不回放旧步骤。'),
    TaskSpec(
        action='assets_read', title='装备与背包', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='assets', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='只读取各号背包、鱼灵和装备洗练状态；不洗练、不升星、不使用物品。'),
    TaskSpec(
        action='battle_read', title='竞技场与爬塔状态', providers=_BATTLE_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='battle', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='只读取竞技场战报、排名、已有阵容和爬塔进度；不匹配对手、不战斗、不领取或消耗。'),
    TaskSpec(
        action='arena_run', title='竞技场战绩筛选与冲榜', providers=_BATTLE_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='arena', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='优先直接挑战历史最近交手获胜的对手，最近落败的先跳过，无战绩时切磋10场至少6胜；逐场复核目标名次、门票大于10及北京时间06:00至22:00前，不购买或付费刷新，未知正式结果不重发。'),
    TaskSpec(
        action='bootstrap_read', title='刷新起号进度', providers=('dream',),
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='bootstrap', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='逐号读取梦想战力、主公和真实主线进度；通关8000关且主公6000级后标记可继续抽功法。'),
    TaskSpec(
        action='bootstrap_cycle', title='循环养成功法号', providers=('dream',),
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='dream_cycle', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='循环领取当前活动和通行证奖励、使用库存道具与爬塔资源，再继续养成；通行证金砖共用本轮预算。'),
    TaskSpec(
        action='bootstrap_prepare', title='一键80亿', providers=('dream',),
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='bootstrap', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='使用已有资源逐号养成，达到80亿即结束并等待手动推过8000关；每步重新核对，不自动购买礼包、推关或抽功法。'),
    TaskSpec(
        action='mainline_read', title='主线状态', providers=_PROGRESSION_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='mainline', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='读取主线当前关卡、章节和已通关数；主线进度只认 role.levelId，不使用爬塔或普通等级字段。'),
    TaskSpec(
        action='mainline_run', title='主线推关', providers=_PROGRESSION_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='mainline', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='按已通关数设置目标逐关推进；每关等待服务端战斗时间并复核只推进一关，结果未知不重发。'),
    TaskSpec(
        action='cultivation_read', title='功法状态', providers=_PROGRESSION_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='cultivation', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='主线已通关8000关后读取功法赛季、挂机状态和累计产出；领取资格仍由服务器判定。'),
    TaskSpec(
        action='cultivation_claim', title='领取挂机残卷', providers=_PROGRESSION_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='cultivation', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='主线已通关8000关且功法挂机已开始时单次领取残卷，核对同赛季进度和库存；未知结果不重发。'),
    TaskSpec(
        action='cultivation_draw', title='一键抽功法', providers=('dream',),
        concurrency=CONCURRENCY_LIMITS['cultivation'], client_kind='legacy_draw', concurrency_group='cultivation',
        max_accounts=200, requires_verified=True,
        description='梦想主公6000级且通关8000关后，按残卷和钻石预算准备10级丹炉，再按抽数抽取；命中珍可停止，只回收本轮新生成且未锁定未装备的低品质功法。'),
    TaskSpec(
        action='items_read',title='道具库存',providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'],client_kind='items',concurrency_group='normal',
        max_accounts=200,requires_verified=True,
        description='读取各号招募令、宝箱和其他道具的已知可用库存，状态不全不当作零。'),
    TaskSpec(
        action='items_use',title='按数量使用道具',providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'],client_kind='items',concurrency_group='normal',
        max_accounts=200,requires_verified=True,
        description='手动点击执行本次数量；服务器执行前读取库存，十连优先、余数单抽，不买材料；未知请求持久记录且不重发。'),
    TaskSpec(
        action='weekly_read', title='周活动进度', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='weekly', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='读取本号当前宝箱周、招募周的真实轮数、积分、期限与档位奖励状态；不消耗材料。'),
    TaskSpec(
        action='weekly_run', title='宝箱周与招募周', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='weekly', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='按本期目标轮数使用招募券和已验证积分的宝箱，每步复核活动进度与自动档位奖；整轮自选奖励待指定选择。'),
    TaskSpec(
        action='weekly_fill',title='补齐当前轮',providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'],client_kind='weekly',concurrency_group='normal',
        max_accounts=200,requires_verified=True,
        description='每号重新读取自己的本期当前轮，使用已有招募令和已核实积分的宝箱最多补齐该轮；不追完所有轮。'),
    TaskSpec(
        action='round_rewards_read',title='轮次奖励查看',providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'],client_kind='round_rewards',concurrency_group='normal',
        max_accounts=200,requires_verified=True,
        description='读取当前周期的完整轮次、自选奖励选项与已领轮数；不消耗材料、不默认选择奖励。'),
    TaskSpec(
        action='round_rewards_claim',title='领取轮次自选奖励',providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'],client_kind='round_rewards',concurrency_group='normal',
        max_accounts=200,requires_verified=True,
        description='按逐号明确选择的当前选项和轮数领取，核对本期领取计数；未知结果持久记录且不重发。'),
    TaskSpec(
        action='redeem_codes', title='批量兑换码', providers=_DAILY_PROVIDERS,
        concurrency=CONCURRENCY_LIMITS['normal'], client_kind='redeem', concurrency_group='normal',
        max_accounts=200, requires_verified=True,
        description='按各端独立码库逐号兑换，核对角色兑换记录；已兑或明确失效逐项记录，结果未知时停下且不自动重发。'),
    TaskSpec(
        action='salt_probe', title='盐场状态', providers=('cs','dream','dianfeng'),
        concurrency=CONCURRENCY_LIMITS['salt'], client_kind='salt', concurrency_group='salt',
        max_accounts=200, requires_verified=False,
        description='读取本号俱乐部、战场、成员位置和行军目标；须先保存逐号盐场配置。'),
    TaskSpec(
        action='salt_follow', title='盐场行动', providers=('cs','dream','dianfeng'),
        concurrency=CONCURRENCY_LIMITS['salt'], client_kind='salt', concurrency_group='salt',
        max_accounts=32, requires_verified=True,
        description='按每号配置跟随成员、随机刨附近目标、避战换点返营或前往指定地块；加速按各号设置，随机刨地不挑建筑类型或积分，未知结果停止对应账号。'),
)
_BY_ACTION = MappingProxyType({task.action: task for task in _TASKS})


def lookup_task(action: str) -> TaskSpec:
    """Return an immutable task definition; unknown or malformed actions fail.

    No prefix matching, display-feature lookup or arbitrary game command is
    accepted. Provider selection and state validation belong to the caller.
    """
    if not isinstance(action, str) or action not in _BY_ACTION:
        raise ValueError('此任务尚未开放')
    return _BY_ACTION[action]


def task_capabilities(provider: str | None = None) -> list[dict]:
    """Return fresh JSON-compatible registered-task descriptions.

    With a provider, include only its registered task entry points. An omitted
    provider returns all tasks. This list contains no per-account eligibility,
    login state, historical live-evidence status or executable function.
    """
    if provider is not None and (not isinstance(provider, str) or provider not in PROVIDER_NAMES):
        raise ValueError('不支持的游戏端')
    return [
        {'action': task.action, 'title': task.title, 'providers': list(task.providers),
         'concurrency': task.concurrency, 'client_kind': task.client_kind,
         'concurrency_group': task.concurrency_group, 'max_accounts': task.max_accounts,
         'requires_verified': task.requires_verified, 'description': task.description}
        for task in _TASKS if provider is None or provider in task.providers
    ]
