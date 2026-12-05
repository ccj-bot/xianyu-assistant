"""Evidence-bounded feature descriptions; this module never executes tasks.

`status` describes implementation/live evidence, not an individual job result.
Runtime capabilities may restrict `available_providers`; a boolean task switch
cannot promote a planned strategy into a live-verified feature.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy


PROVIDER_NAMES = {'cs': '创世', 'wushuang': '无双', 'dream': '梦想','dianfeng':'巅峰'}
STATUS_LABELS = {'live': '已有实测', 'partial': '部分验证',
                 'read_only': '只读适配', 'planned': '待开发'}
GROUP_LABELS = {'daily': '日常', 'assets': '养成与物品', 'salt': '盐场', 'peach': '蟠桃', 'flag': '夺旗'}
ALL = ('cs', 'wushuang', 'dream')

# Transcribed from web_script_audit.json and WEB_SCRIPT_REFERENCE.md. These are
# observed UI options, not proof that the paid backend executes successfully.
REFERENCE_UI_FEATURES = {
    'daily': ('idle reward', 'tower', 'arena', 'club sign-in', 'daily welfare', 'activity rewards'),
    'salt_field': ('automatic entry after 19:55',
        'independent / same-club specified follow / same-club random follow',
        'follow priority up to 3 players', 'reconnection option', 'resurrection item limit'),
    'peach_event': ('Saturday automatic entry after 19:55',
                   'low-power and high-power modes', 'reconnection option'),
    'assets': ('specified refining with grade, ratio and auto lock', 'slot opening',
               'pearl refining with three attributes', 'pet refining by grade and attributes',
               'five lineup presets', 'item quantities and ordered progress'),
}
_REFERENCE_IDS = {
    ('daily', 'idle reward'): ('daily_hangup',),
    ('daily', 'tower'): ('daily_tower',),
    ('daily', 'arena'): ('daily_arena',),
    ('daily', 'club sign-in'): ('daily_club_signin',),
    ('daily', 'daily welfare'): ('daily_welfare',),
    ('daily', 'activity rewards'): ('daily_activity_rewards',),
    ('salt_field', 'automatic entry after 19:55'): ('salt_timed_entry',),
    ('salt_field', 'independent / same-club specified follow / same-club random follow'):
        ('salt_follow', 'salt_autonomous', 'salt_random_follow'),
    ('salt_field', 'follow priority up to 3 players'): ('salt_priority3',),
    ('salt_field', 'reconnection option'): ('salt_reconnect',),
    ('salt_field', 'resurrection item limit'): ('salt_revive_limit',),
    ('peach_event', 'saturday automatic entry after 19:55'): ('peach_timed_entry',),
    ('peach_event', 'low-power and high-power modes'): ('peach_low_power', 'peach_high_power'),
    ('peach_event', 'reconnection option'): ('peach_reconnect',),
    ('assets', 'specified refining with grade, ratio and auto lock'):
        ('assets_refining', 'assets_refine_targets', 'assets_refine_auto'),
    ('assets', 'slot opening'): ('assets_refine_open',),
    ('assets', 'pearl refining with three attributes'): ('assets_pearl_refining',),
    ('assets', 'pet refining by grade and attributes'): ('assets_pet_refining',),
    ('assets', 'five lineup presets'): ('assets_lineups',),
    ('assets', 'item quantities and ordered progress'): ('assets_item_use',),
}


def parse_reference_features(audit):
    """Map recognized UI labels to catalog IDs without inferring capabilities.

    Account-management labels and unknown future labels remain outside these
    recognized feature groups. The source audit is optional at runtime/deployment.
    """
    if not isinstance(audit, Mapping):
        raise ValueError('网页功能审计格式无效')
    confirmed = audit.get('confirmed_ui_features', {})
    if not isinstance(confirmed, Mapping):
        raise ValueError('网页功能审计格式无效')
    result = {}
    for group in REFERENCE_UI_FEATURES:
        values = confirmed.get(group, [])
        if not isinstance(values, (list, tuple)) or any(not isinstance(v, str) for v in values):
            raise ValueError('网页功能标签格式无效')
        for label in values:
            for feature_id in _REFERENCE_IDS.get((group, label.strip().casefold()), ()):
                reference = {'group': group, 'label': label}
                if reference not in result.setdefault(feature_id, []):
                    result[feature_id].append(reference)
    return result


def _row(feature_id, name, group, provider_status, description, evidence, *, capability=None,
         source='web_script_ui'):
    return {'id': feature_id, 'name': name, 'group': group,
            'provider_status': provider_status, 'description': description,
            'evidence': evidence, 'capability': capability, 'reference_source': source}


def _planned():
    return dict.fromkeys(ALL, 'planned')


_FEATURES = (
    _row('salt_random_dig','随机及避战刨地','salt',{'cs':'partial','dream':'partial','dianfeng':'partial'},
        '逐号或整组保存随机或避战刨地模式；避战检测驻敌与来袭行军，换安全目标，无目标返营；所有模式遵守开场20分钟大本营保护，撤离改道待现场验证。优先脚下和最近可刨目标，不筛积分或建筑类型；目标失效重新选，明确拒绝暂时跳过，保留跟随、加速、免费复活和掉线恢复。盐场未开放，当前仅离线验证。',
        ['salt_random.py','salt_actions.py','docs/SALT_RANDOM_DIG.md','tests/test_salt_random.py'],capability='salt',source='user_request'),
    _row('growth_modules','战斗养成七模块','assets',{'cs':'partial','wushuang':'partial','dianfeng':'partial','dream':'planned'},
        '单号装备洗练、宠物与宠物洗练、玩具技能、武将星级、鱼灵升星换装及鱼灵属性候选。按次数执行、目标命中停止和自动锁定；鱼灵候选手动应用，不处理鱼珠技能。消耗路径已做离线回归，实号消耗尚未验收。',
        ['growth_client.py','growth_state.py','growth_task.py','docs/GROWTH_ADAPTER.md','tests/test_growth.py'],capability='growth_run',source='user_request'),
    _row('daily_today','今日完成情况与失败项重试','daily',dict.fromkeys(PROVIDER_NAMES,'partial'),
        '按北京时间展示签到、基础领奖和日常清单状态；按分组执行未完成项目，基础领奖重试会跳过本日已有成功回执的项目。',
        ['today_summary.py','basic_daily_task.py','static/today-view.js'],source='user_request'),
    _row('account_task_queue','同号任务排队接续','daily',dict.fromkeys(PROVIDER_NAMES,'partial'),
        '手动提交可进入本号队列，按顺序执行；等待中的任务不占普通并发名额，可单独取消排队。',
        ['jobs.py','tests/test_overall_0917.py'],source='user_request'),
    _row('salt_group_settings','俱乐部分组统一配置','salt',{'cs':'partial','dream':'partial','dianfeng':'partial'},
        '一个俱乐部一个组，统一保存跟随成员、目的地、行动与加速；下次启动生效，正在运行的任务保留原配置。',
        ['salt_group_settings.py','static/shared-salt-view.js'],capability='salt',source='user_request'),
    _row('dianfeng_daily_items','巅峰基础日常、签到与招募开箱','daily',{'dianfeng':'partial'},
        '使用巅峰签名连接执行邮件、挂机、俱乐部签到、每日签到、招募和四类宝箱。',
        ['daily_client.py','rewards_client.py','item_use_client.py','tests/test_overall_0917.py'],capability='daily',source='user_request'),
    _row('dianfeng_welfare_weekly','巅峰卡福利、任务档位与招募周','daily',{'dianfeng':'partial'},
        '按原客户端的登录资源版本核对福利卡、已拥有特权卡和日周任务档位；支持先刷新福利再领取，读取本期周活动、补齐当前轮和按目标轮次招募。宝箱周积分仍待活动开放后验证。',
        ['daily_reward_configs.json','weekly_event_configs.json','rewards_config.py','tests/test_dianfeng_rewards_weekly.py'],capability='daily_rewards',source='user_request'),
    _row('dianfeng_round_rewards','巅峰轮次自选奖励','daily',{'dianfeng':'partial'},
        '读取本期已完成轮数和奖励选项，明确选择奖励后填入待领轮数，点击领取后复核领取计数。',
        ['weekly_round_rewards.py','round_reward_client.py'],capability='round_rewards_claim',source='user_request'),
    _row('dianfeng_redeem','巅峰兑换码','daily',{'dianfeng':'partial'},
        '独立保存巅峰码库，按本号兑换记录跳过已兑换或失效项；编辑后可一键保存并兑换。',
        ['redeem_client.py','redeem_task.py'],capability='redeem_codes',source='user_request'),
    _row('dianfeng_assets','巅峰装备背包与宠物读取','assets',{'dianfeng':'partial'},
        '读取背包、鱼灵、鱼珠、装备词条、宠物与当前阵容；名称来自同端客户端资料，仅供显示。',
        ['assets_client.py','assets_task.py','assets_reference.json'],capability='assets_read',source='user_request'),
    _row('dream_bootstrap','起号到80亿与手动推关交接','daily',{'dream':'partial'},
        '使用已有资源逐号养成到80亿后结束任务；手动推过8000关后刷新，只有真实关卡和主公等级满足时才显示可继续功法。礼包采购、注册与抽功法独立执行。',
        ['bootstrap_task.py','bootstrap_growth.py','bootstrap_client.py','docs/DREAM_LEGACY_BOOTSTRAP_WORKFLOW.md'],
        capability='bootstrap_prepare',source='user_request'),
    _row('daily_workflow','逐号日常清单与独立定时','daily',dict.fromkeys(ALL,'partial'),
        '按各号清单顺序执行基础领奖、签到卡福利、可选资产/道具同步与周活动；创世、无双可加入战斗状态读取。新增读取默认关闭，未知结果停止后续步骤。',
        ['daily_workflow.py','workflow_runner.py','tests/test_daily_workflow.py','tests/test_workflow_runner.py'],
        capability='daily_workflow',source='user_request'),
    _row('dianfeng_connection','巅峰登录与角色验证','daily',{'dianfeng':'live'},
        '已有真实账号登录与刷新验证；合区后先读取已有角色并明确选择，分别绑定角色ID和角色服，保留原认证默认服。已开放盐场逐号跟随设置。',
        ['dianfeng_login.py','tests/test_dianfeng_login.py'],capability='probe',source='user_request'),
    _row('game_account_registration','单个游戏账号注册','daily',{'cs':'planned','wushuang':'planned','dream':'partial','dianfeng':'partial'},
        '梦想与巅峰提供独立注册验证码和一次提交回执；注册不会自动登录、创建角色或保存为托管账号。创世、无双注册协议仍待核实；已有角色选择与正常登录独立处理。',
        ['onboarding_service.py','onboarding_routes.py','static/onboarding-view.js','docs/ACCOUNT_ONBOARDING_AUDIT.md'],
        capability='registration',source='user_request'),
    _row('game_role_creation','创建新角色','daily',dict.fromkeys(PROVIDER_NAMES,'planned'),
        '尚未开放新建角色；已有角色列表为空时停止正常接入，不把注册或登录失败自动转为创建角色。',
        ['account_onboarding.py','onboarding_service.py','docs/ACCOUNT_ONBOARDING_AUDIT.md'],source='user_request'),
    _row('assets_inventory','背包与限时物品','assets',dict.fromkeys(ALL,'read_only'),
        '逐号读取物品及数量；限时实例单列，缺字段保留未知；礼包抽奖记录不混入库存。物品名称为同端客户端参考。',
        ['assets_task.py','item_state.py','ITEM_ADAPTER.md'],source='user_request'),
    _row('assets_fish','鱼灵、珍珠与装备关系','assets',dict.fromkeys(ALL,'read_only'),
        '读取图鉴、装备和珍珠关联；关联列表不是完整鱼灵背包，不根据ID猜星级。鱼珠词条另列。',
        ['fish_state.py','FISH_ADAPTER.md','pearl_state.py'],source='user_request'),
    _row('assets_refining','装备双面洗练属性','assets',dict.fromkeys(ALL,'read_only'),
        '分别查看装备属性面与翻面词条、品质、锁定和累计次数。翻面不是待替换的新结果。',
        ['refine_state.py','REFINE_ADAPTER.md','WEB_SCRIPT_REFERENCE.md'],source='user_request_and_web_script_ui'),
    _row('assets_refine_targets','逐号逐装备的洗练目标','assets',dict.fromkeys(ALL,'partial'),
        '可设置目标属性、品质、数值比例和条数；命中自动锁定、间隔、普通/锁定材料预算分别保存。品质与比例同填须同时满足，当前仅预览。',
        ['refine_rules.py','refine_service.py','WEB_SCRIPT_REFERENCE.md'],capability='assets_read',source='user_request_and_web_script_ui'),
    _row('assets_refine_auto','按目标自动洗练','assets',_planned(),
        '实际消耗、锁定费用和确认流程仍需当前规则及单件验证；没有注册消耗任务。',
        ['REFINE_ADAPTER.md','refine_rules.py','WEB_SCRIPT_REFERENCE.md'],source='user_request_and_web_script_ui'),
    _row('assets_refine_open','装备开孔淬炼','assets',_planned(),
        '网页另有按武将、部位补累计次数的开孔流程，会覆盖旧词条；当前保留锁定的洗练设置不执行该流程。',
        ['WEB_SCRIPT_REFERENCE.md','REFINE_ADAPTER.md']),
    _row('assets_pearl_refining','鱼珠固定与临时词条','assets',dict.fromkeys(ALL,'read_only'),
        '三端读取鱼珠固定槽、临时槽和武将关联；临时词条单列且尚未生效，鱼珠锁定不套用装备槽锁。追三属性的实际淬炼尚未开启。',
        ['pearl_state.py','PEARL_ADAPTER.md','WEB_SCRIPT_REFERENCE.md']),
    _row('assets_pet_refining','宠物目标品阶与副属性淬炼','assets',_planned(),
        '网页可按精炼方案、目标品阶和副属性追词条；当前已读取宠物状态，消耗、配表和成功回执仍需独立适配，没有淬炼执行入口。',
        ['WEB_SCRIPT_REFERENCE.md']),
    _row('assets_pets','宠物状态与淬炼词条','assets',dict.fromkeys(ALL,'read_only'),
        '随装备与背包同步宠物列表、当前宠物、等级、星级ID、锁定和当前淬炼槽；缺失字段保留未知，品质需当前同端配置核实，不执行宠物养成。',
        ['pet_state.py','docs/PET_READ_ADAPTER.md','tests/test_pet_state.py','tests/test_pet_assets.py'],
        source='user_request_and_web_script_ui'),
    _row('assets_cultivation','功法状态、残卷与养成','assets',dict.fromkeys(ALL,'partial'),
        '创世、无双、梦想已接入主线8000关门槛、功法状态读取和单次挂机残卷领取；结果不明不重发。生成、宝箱升级、装备、赠送、分解和付费仍未开放。',
        ['cultivation_client.py','cultivation_state.py','cultivation_task.py','docs/CULTIVATION_AUDIT.md'],
        capability='cultivation_read',source='user_request'),
    _row('assets_lineups','五套阵容本地预览','assets',dict.fromkeys(ALL,'read_only'),
        '读取当前阵容，保存、查看或删除五套账号、端、角色与区服绑定的本地预览，并逐槽对比差异；未返回字段保留未知，不切换游戏阵容。',
        ['lineup_state.py','lineup_service.py','tests/test_lineup_state.py','tests/test_lineup_api.py']),
    _row('assets_fish_actions','鱼灵合成、升星与换装','assets',_planned(),
        '已核对不同请求路径与合成产物ID语义；成本、产物和装备转移需逐项验证，尚未执行。',
        ['FISH_ADAPTER.md'],source='user_request'),
    _row('assets_item_use','按物品类型批量使用','assets',dict.fromkeys(ALL,'partial'),
        '在各端道具页同步库存，按每号最多使用数量执行招募和木/青铜/黄金/铂金箱；其他道具展示库存，未核实操作不执行。',
        ['item_use.py','item_use_client.py','WEB_SCRIPT_REFERENCE.md'],capability='items_use',source='user_request_and_web_script_ui'),
    _row('weekly_current_round','补齐当前轮','daily',dict.fromkeys(ALL,'partial'),
        '逐号读取本期当前轮后补齐，不追完全部轮；活动周期或规则改变即停止。',
        ['weekly_fill.py'],capability='weekly_fill',source='user_request'),
    _row('weekly_round_choices','领取轮次自选奖励','daily',dict.fromkeys(ALL,'partial'),
        '独立读取本期已完成/已领轮数，在当前配置可核实时明确选择奖励和轮数；普通档位奖自动发放，未核实选项不代选。',
        ['weekly_round_rewards.py','round_reward_client.py'],capability='round_rewards_claim',source='user_request'),
    _row('daily_hangup', '领取挂机奖励', 'daily', dict.fromkeys(ALL, 'live'),
        '创世、无双、梦想均有成功响应；无双和梦想还完成任务前后角色复核。只领取当前奖励。',
        ['live_single_account_check.json', 'daily_single_live_check.json', 'daily_plans.py'], capability='daily'),
    _row('daily_mail', '领取邮件附件', 'daily', {'cs': 'live', 'wushuang': 'live', 'dream': 'partial'},
        '创世邮件实测成功；无双系统和日常邮件成功；梦想系统邮件成功、日常邮件返回拒绝。保留各次结果。',
        ['live_single_account_check.json', 'daily_single_live_check.json', 'wushuang_batch_live_check.json',
         'daily_plans.py'], capability='daily', source='existing_implementation'),
    _row('daily_club_signin', '俱乐部签到', 'daily', {'cs': 'partial', 'wushuang': 'partial', 'dream': 'live'},
        '梦想签到有成功响应；创世留存记录含10000拒绝，无双实测为2300190。拒绝不会算作签到完成。',
        ['live_single_account_check.json', 'daily_single_live_check.json', 'wushuang_batch_live_check.json'],
        capability='daily'),
    _row('daily_welfare', '充值签到与尊享卡福利', 'daily', dict.fromkeys(ALL,'partial'),
        '“签到与卡福利”包含充值页内每日签到，以及福利卡、周卡、月卡、终身卡；逐号核对权益与本日领取时间。梦想使用独立当前配表。任务积分及日周档位仍受当前规则和角色状态检查，尚未实测开放。',
        ['release_live_check.json', 'rewards_provider_live_check.json', 'daily_rewards.py',
         'card_rewards.py', 'rewards_task.py', 'rewards_config.py'], capability='daily_rewards'),
    _row('daily_activity_rewards', '活动奖励', 'daily', _planned(),
        '网页存在此项；各活动领取条件、版本和参数仍须逐项核验，当前基础领奖没有通用活动奖励步骤。',
        ['daily_plans.py', 'jobs.py']),
    _row('weekly_recruit','招募周按目标推进','daily',dict.fromkeys(ALL,'partial'),
        '按本期真实轮数和末档使用招募令推进，每次重新核对角色、活动进度和档位记录；整轮自选奖待设置。',
        ['weekly_events.py','weekly_task.py','weekly_calibration_live_check.json'],capability='weekly_run',source='user_request'),
    _row('daily_redeem_codes','按端批量兑换码','daily',dict.fromkeys(ALL,'partial'),
        '各端独立码库、逐号复核兑换标记；已兑跳过，已失效与过期分别记录，结果未知停止该号。默认码由用户提供，有效性以游戏真实响应为准。',
        ['redeem_codes.py','redeem_client.py','redeem_task.py'],capability='redeem_codes',source='user_request'),
    _row('weekly_boxes','宝箱周按目标推进','daily',{'cs':'planned','wushuang':'planned','dream':'partial'},
        '梦想本期已验证木箱1分、高级箱50分；按本期目标使用已有箱子。创世、无双当前未开放宝箱周，不能套梦想积分。',
        ['weekly_events.py','weekly_task.py','weekly_calibration_live_check.json'],capability='weekly_run',source='user_request'),
    _row('daily_arena', '竞技场战绩筛选与冲榜', 'daily', {'cs':'partial','wushuang':'partial'},
        '优先挑战历史最近交手获胜的对手，最近落败的先跳过；无战绩时切磋10场至少6胜。门票大于10，北京时间06:00至22:00前，按实际排名停止，不购买或付费刷新。',
        ['arena_policy.py','arena_task.py','docs/ARENA_SPARRING_ADAPTER.md','tests/test_arena_queue.py'],
        capability='arena_run',source='user_request'),
    _row('daily_tower', '爬塔', 'daily', _planned(),
        '当前可读取创世、无双爬塔进度，尚未接入自动爬塔与章节奖励队列；爬塔层数和主线通关数分别处理。',
        ['battle_daily.py','battle_task.py','docs/MAINLINE_AUDIT.md']),
    _row('daily_mainline','主线推关','daily',dict.fromkeys(ALL,'partial'),
        '已接入主线状态读取与目标推关；主线levelId/chapter独立于tower.id。每关按服务端战斗时间等待，结算后只接受明确成功并复核只推进一关；失败、无进展或结果未知停止。',
        ['mainline_client.py','mainline_state.py','mainline_task.py','docs/MAINLINE_AUDIT.md'],
        capability='mainline_read',source='user_request'),
    _row('battle_status','战斗状态读取','daily',{'cs':'read_only','wushuang':'read_only'},
        '只读展示爬塔状态、已绑定身份的竞技场本人排名与受限战报；不完整字段保留未知，免费次数需当前动态规则核实，不执行战斗。',
        ['battle_daily.py','battle_client.py','battle_task.py','arena_state.py','docs/ARENA_READ_ADAPTER.md','tests/test_battle_task.py']),
    _row('salt_follow', '逐号指定成员跟随', 'salt', {'cs': 'partial','dream':'partial','dianfeng':'partial'},
        '三端逐号选择成员角色ID跟随或指定地块，默认到达后自动刨地或点人；巅峰读取、布阵与回城已实测，完整动作流程仅离线验证；梦想待重登验收。',
        ['salt_panel_live_check.json', 'salt_end_live_check.json', 'club_roster_live_check.json',
         'salt.py', 'jobs.py', 'tests/test_follow_integration.py', 'tests/test_salt_resilience.py'], capability='salt'),
    _row('salt_speedup', '行军与金砖加速', 'salt', {'cs': 'live','dream':'partial','dianfeng':'partial'},
        '创世单号行军、金砖加速和多次会合已实测；新配置连续加速，成功响应后直接继续循环，完整原生动作流程仍待下一场实测。',
        ['salt_panel_live_check.json', 'salt_end_live_check.json', 'salt.py'], capability='salt',
        source='existing_implementation'),
    _row('salt_priority3', '最多三名跟随目标优先级', 'salt', _planned(),
        '网页支持最多三名目标；当前每号仅保存一名成员，没有优先级切换策略。',
        ['club.py', 'jobs.py', 'salt.py']),
    _row('salt_autonomous', '自主行动策略', 'salt', _planned(),
        '网页存在独立行动模式；当前只实现指定目标跟随，未开放自主选地块和进攻策略。',
        ['salt.py', 'jobs.py']),
    _row('salt_random_follow', '同俱乐部随机跟随', 'salt', _planned(),
        '尚未实现随机目标选择、有效性检查及切换规则，当前使用各号明确保存的成员。',
        ['club.py', 'salt.py', 'jobs.py']),
    _row('salt_timed_entry', '盐场定时进场', 'salt', _planned(),
        '网页有19:55后自动进场选项；当前需手动启动盐场任务，现有定时器只调度基础领奖。',
        ['jobs.py']),
    _row('salt_reconnect', '盐场断线恢复', 'salt', {'cs':'partial','dream':'partial','dianfeng':'partial'},
        '读取连接中断后最多8轮恢复连接，重新读取原战场和本号状态；各账号独立恢复，未知消耗结果不重复发送。',
        ['game_client.py', 'salt.py', 'jobs.py','tests/test_salt_resilience.py'],capability='salt'),
    _row('salt_revive_limit', '复活道具上限', 'salt', _planned(),
        '网页有复活道具额度；当前不使用复活道具；免费复活就绪后自动重新布阵，复活道具额度策略尚未实现。',
        ['salt.py', 'jobs.py']),
    _row('salt_end_stop', '本场结束自动停止', 'salt', {'cs': 'live','dream':'partial','dianfeng':'partial'},
        '创世真实战场在21:00进入结束状态后，任务自动完成；暂停、继续、停止也已实测。',
        ['salt_end_live_check.json', 'salt_panel_live_check.json', 'jobs.py'], capability='salt',
        source='existing_implementation'),
    _row('peach_state', '蟠桃入口与任务只读适配', 'peach', {'cs': 'read_only'},
        '已有创世入口、任务进度读取和初始地图解析组件；仅静态及离线检查，尚未验证现场自动行动。',
        ['activities.py', 'ACTIVITY_COMPATIBILITY.md', 'activities_offline_checks.json'],
        source='existing_implementation'),
    _row('peach_low_power', '蟠桃低战模式', 'peach', _planned(),
        '网页存在低战模式；当前没有可执行的低战托管策略，先核实真实活动地图、任务与生存规则。',
        ['activities.py', 'ACTIVITY_COMPATIBILITY.md']),
    _row('peach_high_power', '蟠桃高战模式', 'peach', _planned(),
        '网页存在高战模式；当前没有可执行的高战抢车、战斗或路线策略。',
        ['activities.py', 'ACTIVITY_COMPATIBILITY.md']),
    _row('peach_timed_entry', '蟠桃定时进场', 'peach', _planned(),
        '网页有周六19:55后自动进场选项；本工具尚未实现，应以各端真实日历和入口时间为准。',
        ['activities.py', 'jobs.py']),
    _row('peach_reconnect', '蟠桃断线恢复', 'peach', _planned(),
        '尚未实现活动通知差量缓存和重连重建，不能使用旧地图直接恢复行动。',
        ['activities.py', 'ACTIVITY_COMPATIBILITY.md']),
    _row('flag_state', '夺旗入口与模式只读适配', 'flag', {'cs': 'read_only'},
        '已按创世客户端规则区分普通盐场与夺旗并准备只读查询；未做夺旗现场验证，未开放行动任务。',
        ['activities.py', 'ACTIVITY_COMPATIBILITY.md', 'activities_offline_checks.json'], source='user_request'),
    _row('flag_auto', '夺旗自动托管', 'flag', _planned(),
        '来自用户需求；网页审计未确认夺旗功能。占旗、支援、路线和战斗策略须单独开发及实测。',
        ['activities.py', 'ACTIVITY_COMPATIBILITY.md'], source='user_request'),
)

_DEFAULT_PROVIDER_CAPABILITIES = {
    'cs': {'daily': True, 'daily_rewards': True,'daily_workflow':True, 'assets_read':True, 'weekly_run':True,'weekly_fill':True,'round_rewards_claim':True,'items_use':True,'redeem_codes':True,'arena_run':True,'mainline_read':True,'mainline_run':True,'cultivation_read':True,'cultivation_claim':True,'salt': True},
    'wushuang': {'daily': True, 'daily_rewards': True,'daily_workflow':True, 'assets_read':True, 'weekly_run':True,'weekly_fill':True,'round_rewards_claim':True,'items_use':True,'redeem_codes':True,'arena_run':True,'mainline_read':True,'mainline_run':True,'cultivation_read':True,'cultivation_claim':True,'salt': False},
    'dream': {'daily': True, 'daily_rewards': True,'daily_workflow':True, 'assets_read':True, 'weekly_run':True,'weekly_fill':True,'round_rewards_claim':True,'items_use':True,'redeem_codes':True,'mainline_read':True,'mainline_run':True,'cultivation_read':True,'cultivation_claim':True,'registration':True,'salt': False},
    'dianfeng': {'probe':True,'registration':True},
}


for _provider in ('cs','wushuang','dianfeng'):
    _DEFAULT_PROVIDER_CAPABILITIES[_provider]['growth_run']=True

def _aggregate(statuses):
    values = set(statuses)
    if values == {'live'}:
        return 'live'
    if values.intersection({'live', 'partial'}):
        return 'partial'
    if 'read_only' in values:
        return 'read_only'
    return 'planned'


def feature_catalog(capabilities=None, *, reference_audit=None):
    """Return a fresh JSON-compatible display catalog, never task commands.

    `capabilities` accepts the existing /api/state capabilities object. Missing
    or non-boolean provider switches are closed when an object is supplied.
    Existing execution entry points remain authoritative for job admission.
    """
    if capabilities is not None and not isinstance(capabilities, Mapping):
        raise ValueError('功能开关格式无效')
    provider_caps = (_DEFAULT_PROVIDER_CAPABILITIES if capabilities is None
                     else capabilities.get('providers', {}))
    if not isinstance(provider_caps, Mapping):
        raise ValueError('游戏端功能开关格式无效')
    source = ({'confirmed_ui_features': REFERENCE_UI_FEATURES}
              if reference_audit is None else reference_audit)
    references = parse_reference_features(source)
    result = []
    for definition in _FEATURES:
        row = deepcopy(definition)
        if row['id'] in ('assets_refine_auto','assets_pet_refining','assets_fish_actions','assets_pearl_refining'):
            row['provider_status']={'cs':'partial','wushuang':'partial','dianfeng':'partial','dream':'planned'}
            row['capability']='growth_run'
            row['description']={
                'assets_refine_auto':'战斗养成中按单件当前属性面洗练，保留锁定词条，支持目标属性、颜色和数值、次数及命中自动锁定；不购买材料。',
                'assets_pet_refining':'战斗养成中按所选宠物的真实槽位与UID洗练，保留锁定组，按目标或次数停止。',
                'assets_fish_actions':'战斗养成中按所选鱼灵升星、装备或卸下，每步重新核对当前归属和实际结果；未做自动合成。',
                'assets_pearl_refining':'战斗养成中对已装备鱼灵生成属性候选，查看后手动应用；固定属性与候选分开，不应用或覆盖技能候选。'
            }[row['id']]
            row['evidence']=['growth_task.py','docs/GROWTH_ADAPTER.md','tests/test_growth.py']
            if row['id']=='assets_fish_actions':row['name']='鱼灵升星与换装'
        if row['id'] in ('assets_refine_auto','assets_pet_refining','assets_fish_actions','assets_pearl_refining'):
            row['provider_status']={'cs':'partial','wushuang':'partial','dianfeng':'partial','dream':'planned'}
            row['capability']='growth_run'
            row['description']={
                'assets_refine_auto':'战斗养成中按单件当前属性面洗练，保留锁定词条，支持目标属性、颜色和数值、次数及命中自动锁定；不购买材料。',
                'assets_pet_refining':'战斗养成中按所选宠物的真实槽位与UID洗练，保留锁定组，按目标或次数停止。',
                'assets_fish_actions':'战斗养成中按所选鱼灵升星、装备或卸下，每步重新核对当前归属和实际结果；未做自动合成。',
                'assets_pearl_refining':'战斗养成中对已装备鱼灵生成属性候选，查看后手动应用；固定属性与候选分开，不应用或覆盖技能候选。'
            }[row['id']]
            row['evidence']=['growth_task.py','docs/GROWTH_ADAPTER.md','tests/test_growth.py']
            if row['id']=='assets_fish_actions':row['name']='鱼灵升星与换装'
        if row['id'] in ('assets_refine_auto','assets_pet_refining','assets_fish_actions','assets_pearl_refining'):
            row['provider_status']={'cs':'partial','wushuang':'partial','dianfeng':'partial','dream':'planned'}
            row['capability']='growth_run'
            row['description']={
                'assets_refine_auto':'战斗养成中按单件当前属性面洗练，保留锁定词条，支持目标属性、颜色和数值、次数及命中自动锁定；不购买材料。',
                'assets_pet_refining':'战斗养成中按所选宠物的真实槽位与UID洗练，保留锁定组，按目标或次数停止。',
                'assets_fish_actions':'战斗养成中按所选鱼灵升星、装备或卸下，每步重新核对当前归属和实际结果；未做自动合成。',
                'assets_pearl_refining':'战斗养成中对已装备鱼灵生成属性候选，查看后手动应用；固定属性与候选分开，不应用或覆盖技能候选。'
            }[row['id']]
            row['evidence']=['growth_task.py','docs/GROWTH_ADAPTER.md','tests/test_growth.py']
            if row['id']=='assets_fish_actions':row['name']='鱼灵升星与换装'
        row['providers'] = list(row['provider_status'])
        row['games'] = [PROVIDER_NAMES[p] for p in row['providers']]
        row['status'] = _aggregate(row['provider_status'].values())
        row['status_label'] = STATUS_LABELS[row['status']]
        row['group_name'] = GROUP_LABELS[row['group']]
        row['reference'] = deepcopy(references.get(row['id'], []))
        row['available_providers'] = []
        capability = row.pop('capability')
        if capability:
            for provider, status in row['provider_status'].items():
                entry = provider_caps.get(provider, {})
                if (status in ('live', 'partial') and isinstance(entry, Mapping)
                        and entry.get(capability) is True):
                    row['available_providers'].append(provider)
        row['available'] = bool(row['available_providers'])
        result.append(row)
    return result
