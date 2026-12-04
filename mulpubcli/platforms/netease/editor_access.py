"""Read-only checks on NetEase's first-party login and authoring pages."""

from __future__ import annotations

from .client import MP, daily_quota_reason

EDITOR_URL = MP + "/subscribe_v4/index.html#/article-publish"
MOBILE_LOGIN_MESSAGE = (
    "网易要求验证绑定手机，请在网易号官网完成滑块和短信验证，再回到此处重新登录。"
)

# Only return a page state. Account labels, phone numbers and form values stay on the page.
_PAGE_STATE = """() => {
    if (location.protocol !== 'https:' || !/(^|\\.)163\\.com$/.test(location.hostname)) return false;
    const visible = element => !!element?.getClientRects().length;
    const text = document.body?.innerText || '';
    if (text.includes('当前认证手机号码') && text.includes('获取验证码') &&
        (text.includes('短信验证码验证身份') ||
         visible(document.querySelector('input[placeholder*="验证码"]')))) return 'mobile';
    if (location.hostname === 'mp.163.com' && location.hash.split('?')[0] === '#/article-publish' &&
        visible(document.querySelector('textarea.netease-textarea')) &&
        visible(document.querySelector('[contenteditable="true"]'))) return 'editor';
    return false;
}"""


def mobile_verification_visible(page) -> bool:
    from playwright.sync_api import Error

    try:
        return page.evaluate(_PAGE_STATE) == "mobile"
    except Error:
        # The login loop polls again after the current navigation completes.
        return False


def publish_access_message(page, account: dict) -> str:
    from playwright.sync_api import Error

    try:
        # The login browser owns this tab and closes it when the check ends.
        # Even if the empty editor tries to autosave, the check cannot submit a draft or article.
        page.route("**/publishV2.do*", lambda route: route.abort())
        page.goto(EDITOR_URL, timeout=12_000, wait_until="domcontentloaded")
        state = page.wait_for_function(_PAGE_STATE, timeout=8_000).json_value()
    except Error:
        state = None
    if state == "mobile":
        message = "网易发文页要求绑定手机验证，请在网易号官网完成滑块和短信验证。"
    elif state == "editor":
        message = "网易发文编辑器已打开。"
    else:
        message = "网易账号已登录，暂未能确认发文编辑器是否可用。"
    details = account.get("account_details") or {}
    used, limit = details.get("today_published"), details.get("daily_publish_limit")
    full = daily_quota_reason(account)
    if full:
        return message + full + "。"
    if type(used) is int and used >= 0 and type(limit) is int and limit > 0:
        return message + f"今日已发 {used}/{limit} 篇。"
    return message
