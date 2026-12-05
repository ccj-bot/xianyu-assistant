"""Provider-specific daily command metadata. No clients or network calls.

Wushuang's mail UI passes one scalar EMMailCategory per claim. Its ordinary
attachment check covers system (0) and daily (4) mail only; reports, legion
mail and public notices are deliberately absent from the claim plan.
Static evidence and limitations: WUSHUANG_DAILY.md.
"""
from __future__ import annotations

from enum import IntEnum


class WushuangMailCategory(IntEnum):
    SYSTEM = 0
    REPORT_LORD = 1
    REPORT_BOTTLE = 2
    LEGION = 3
    DAILY = 4
    PUBLIC_NOTICE = 5


SUPPORTED_DAILY_PROVIDERS = frozenset({'cs', 'wushuang', 'dream','dianfeng'})
WUSHUANG_ATTACHMENT_CATEGORIES = (
    WushuangMailCategory.SYSTEM,
    WushuangMailCategory.DAILY,
)

DailyStep = tuple[str, str, dict[str, int]]


def daily_plan(provider: str) -> list[DailyStep]:
    """Return a fresh ordered list of (command, label, params).

    These are candidates for the runner's existing account verification and
    per-command result checks, not a declaration of live compatibility.
    Provider must be explicit; legacy-account fallback belongs to SessionHub.
    Wushuang and Dream use individually verified category parameters; a game
    rejection (for example no available mail or an already-used claim) must
    remain a rejection rather than be counted as a successful reward.
    """
    if provider == 'cs':
        return [
            ('mail_claimallattachment', '邮件附件', {}),
            ('system_claimhangupreward', '挂机奖励', {}),
            ('legion_signin', '俱乐部签到', {}),
        ]
    if provider in ('wushuang', 'dream','dianfeng'):
        return [
            ('mail_claimallattachment', '系统邮件附件',
             {'category': int(WushuangMailCategory.SYSTEM)}),
            ('mail_claimallattachment', '日常邮件附件',
             {'category': int(WushuangMailCategory.DAILY)}),
            ('system_claimhangupreward', '挂机奖励', {}),
            ('legion_signin', '俱乐部签到', {}),
        ]
    raise ValueError('不支持的游戏端日常计划')
