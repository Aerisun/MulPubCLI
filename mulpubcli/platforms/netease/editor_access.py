"""Read-only checks on NetEase's first-party login and authoring pages."""

from __future__ import annotations

from urllib.parse import urlsplit

from mulpubcli.http import HTTPFailure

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
    if ((location.hostname === 'mp.163.com' && location.pathname === '/login.html') ||
        (location.hostname === 'reg.163.com' && location.pathname === '/login')) return 'login';
    if (location.hostname === 'mp.163.com' && location.pathname === '/subscribe_v4/index.html' &&
        location.hash.split('?')[0] === '#/article-publish' &&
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


class EditorAccessError(HTTPFailure):
    """The editor never opened, so this attempt could not have submitted the article."""


def open_publish_editor(page) -> None:
    """Enter the HTTPS editor once and stop at any first-party login or verification gate."""
    from playwright.sync_api import Error, TimeoutError

    try:
        response = page.goto(EDITOR_URL, timeout=30_000, wait_until="domcontentloaded")
    except TimeoutError:
        raise EditorAccessError("打开网易发文页超时", kind="network_timeout") from None
    except Error:
        raise EditorAccessError("无法打开网易发文页", kind="network_error") from None
    if response is not None and response.status >= 400:
        code = response.status
        kind = {
            401: "authentication_required",
            403: "platform_rejected",
            429: "rate_limited",
        }.get(code, "http_error")
        message = "网易发文页要求重新登录" if code == 401 else "网易发文页暂不可用"
        raise EditorAccessError(
            f"{message}（HTTP {code}）", kind=kind, status_code=code
        )

    try:
        state = page.wait_for_function(_PAGE_STATE, timeout=20_000).json_value()
    except Error:
        url = urlsplit(page.url)
        if (url.scheme, url.hostname, url.path, url.fragment.partition("?")[0]) == (
            "https",
            "mp.163.com",
            "/subscribe_v4/index.html",
            "/article-publish",
        ):
            raise EditorAccessError(
                "网易发文页已打开，编辑器未就绪", kind="invalid_response"
            ) from None
        raise EditorAccessError(
            "网易发文入口跳到了其他页面，编辑器未就绪", kind="redirected"
        ) from None
    if state == "login":
        raise EditorAccessError(
            "网易发文入口已转到登录页，请重新登录网易号", kind="authentication_required"
        )
    if state == "mobile":
        raise EditorAccessError(MOBILE_LOGIN_MESSAGE, kind="verification_required")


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
