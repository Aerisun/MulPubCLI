"""网易号（netease）瞬时浏览器登录 — 账号密码换凭证。

网易号后台发布写接口（publishV2.do）对未知第三方工具的风控较严，登录也要求真实
浏览器会话方可长期稳定使用。本模块调用 mulpubcli.browser 共享组件**按需**拉起
无头 Chromium：自动填网易 URS 手机号 + 密码并提交，成功后导出会话 Cookie 到
持久化凭证，随后立即关闭浏览器（finally 兜底）。平时后台零进程、零内存。

账号密码由 CLI 保存在项目本地权限为 600 的独立登录信息文件，供凭证失效时续期；
浏览器会话文件只保存 Cookie 与账号 id。之后 account()/draft() 走 HTTP；发布走浏览器路径。
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from mulpubcli.http import HTTPFailure
from .editor_access import (
    MOBILE_LOGIN_MESSAGE,
    mobile_verification_visible,
    publish_access_message,
)

_URS = 'reg.163.com'
_LOGIN_URL = 'https://mp.163.com/'


class _LoginPageError(Exception):
    """An actionable login-page failure that is safe to show to the customer."""


class _MobileVerificationRequired(Exception):
    """NetEase is requesting the account holder's phone verification."""


def _check_mobile_gate(page) -> None:
    if mobile_verification_visible(page):
        raise _MobileVerificationRequired


class NeteaseLogin:
    """驱动一次网易浏览器登录并导出凭证到持久化文件。"""

    def __init__(self, phone: str, password: str, destination: Path,
                 *, account_id: str = '', fresh_browser: bool = False,
                 on_submitted: Callable[[], None] | None = None,
                 cancel_event: threading.Event | None = None):
        if not isinstance(phone, str) or not isinstance(password, str):
            raise ValueError('网易手机号与密码须为字符串')
        if '\r' in phone or '\n' in phone or '\r' in password or '\n' in password:
            raise ValueError('网易手机号或密码包含非法字符')
        self.phone = phone
        self.password = password
        self.destination = destination
        self.account_id = account_id
        self.fresh_browser = fresh_browser
        self.on_submitted = on_submitted
        self.cancel_event = cancel_event

    def _check_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise _LoginPageError("已取消本次网易登录")

    # ─────────────────────────────────────────────
    # perform 回调：自动填 URS 登录表单并提交
    # ─────────────────────────────────────────────

    def _export(self, context) -> None:
        """把浏览器会话 Cookie 规约为凭证文件。"""
        from mulpubcli.http import add_cookies, save_session
        from .client import USER_AGENT
        import requests
        records = _convert(context.cookies())
        records = [r for r in records if _allowed(r['domain'])]
        if not records:
            return
        self.destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        session = requests.Session()
        add_cookies(session, records)
        save_session(self.destination, session, user_agent=USER_AGENT,
                     network='direct', account_id=self.account_id)

    def _has_authenticated_cookies(self, cookies) -> bool:
        """Require the usable NetEase session and its related account cookies."""
        from .client import SESSION_COOKIE

        required = {SESSION_COOKIE, 'P_INFO', 'S_INFO'}
        valid_names = set()
        for cookie in cookies:
            name = cookie.get('name')
            if (name not in required or not cookie.get('value')
                    or not _allowed(cookie.get('domain', ''))):
                continue
            expires = cookie.get('expires', -1)
            if (
                not isinstance(expires, (int, float))
                or expires < 0
                or expires > time.time()
            ):
                valid_names.add(name)
        return required.issubset(valid_names)

    def _capture_after_login(self, page) -> bool:
        """Wait for a valid login and its related 163.com cookies to settle."""
        previous = None
        stable = 0
        for _ in range(24):
            self._check_cancelled()
            cookies = page.context.cookies()
            # Wait for the complete 163.com cookie jar to settle. Cookies beyond
            # the authentication trio can arrive later and are needed by platform APIs.
            marker = tuple(sorted((c.get('domain'), c.get('name'), c.get('value'),
                                   c.get('path', '/'))
                                  for c in cookies if _allowed(c.get('domain', ''))))
            authenticated = self._has_authenticated_cookies(cookies)
            stable = stable + 1 if marker == previous else 0
            if authenticated and stable >= 4:
                self._export(page.context)
                return True
            previous = marker
            page.wait_for_timeout(250)
        return False

    def _perform(self, page, browser, ctx) -> bool:
        """自动完成 URS 手机密码登录；返回 True=需要真人环节，False=已完成。"""
        self._check_cancelled()
        _check_mobile_gate(page)
        if (
            'login.html' not in page.url
            and self._has_authenticated_cookies(ctx.cookies())
            and self._capture_after_login(page)
        ):
            return False
        # URS iframe 往往晚于顶层 DOM 出现，等它实际载入。
        frame_deadline = time.monotonic() + 10
        urs = next((f for f in page.frames if _URS in f.url), None)
        while urs is None and time.monotonic() < frame_deadline:
            page.wait_for_timeout(100)
            self._check_cancelled()
            _check_mobile_gate(page)
            if (
                'login.html' not in page.url
                and self._has_authenticated_cookies(ctx.cookies())
                and self._capture_after_login(page)
            ):
                return False
            urs = next((f for f in page.frames if _URS in f.url), None)
        if urs is None:
            raise _LoginPageError("网易登录表单未加载，请稍后重试")
        if (
            self._has_authenticated_cookies(ctx.cookies())
            and self._capture_after_login(page)
        ):
            return False
        try:
            urs.click(":text('手机号登录')", timeout=4000)
            try:
                urs.click(".tab0", timeout=2500)
            except Exception:
                pass
            urs.click("#phoneipt", timeout=4000)
            urs.type("#phoneipt", self.phone, delay=30)
            urs.press("#phoneipt", "Escape")          # 关闭账号联想下拉
            urs.click("input[placeholder='请输入密码']", timeout=4000)
            urs.type("input[placeholder='请输入密码']", self.password, delay=40)
            try:
                urs.eval_on_selector(
                    ".m-ckcnt,.ckbox",
                    "e=>{const c=e.querySelector('input[type=checkbox]')||e;"
                    " if(c && !c.checked) c.click(); return c?c.checked:null}")
            except Exception:
                pass
            page_url_before_submit = page.url
            urs_url_before_submit = urs.url
            self._check_cancelled()
            urs.click(".u-loginbtn", timeout=4000)
        except _LoginPageError:
            raise
        except Exception:
            raise _LoginPageError("未能提交网易登录表单，请重试") from None
        if self.on_submitted is not None:
            self.on_submitted()
        # 以实际跳转或验证控件为完成信号；短间隔仅用于检测跨域 iframe 状态。
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            self._check_cancelled()
            _check_mobile_gate(page)
            navigated = (
                page.url != page_url_before_submit
                or urs.url != urs_url_before_submit
            )
            if (
                navigated
                and self._has_authenticated_cookies(ctx.cookies())
                and self._capture_after_login(page)
            ):
                return False
            try:
                yidun = urs.eval_on_selector_all(
                    ".yidun,.yidun_panel,iframe[src*=dun]", "e=>e.length")
            except Exception:
                yidun = 0
            if yidun:
                return True
            page.wait_for_timeout(250)
        raise _LoginPageError("网易尚未确认登录，请到网易号官网查看账号状态后重试")

    # ─────────────────────────────────────────────
    # 入口
    # ─────────────────────────────────────────────

    def _verify_credential(self, staged: Path) -> dict:
        from .client import NeteaseWeb

        try:
            client = NeteaseWeb.load(staged)
            try:
                info = client.account()
                if self.account_id and str(info.get("id", "")) != str(self.account_id):
                    return {
                        "platform": "netease",
                        "status": "failed",
                        "message": "浏览器登录的网易账号与原账号不一致，未替换凭证",
                    }
                client.save(staged)
            finally:
                client.close()
        except HTTPFailure as exc:
            phone_check = (
                exc.kind == "verification_required" and str(exc.code) == "100030"
            )
            return {
                "platform": "netease",
                "status": "need_human" if phone_check else "failed",
                "message": MOBILE_LOGIN_MESSAGE
                if phone_check
                else f"凭证已导出但核验失败：{exc.user_message()}",
                **exc.safe_details(),
            }
        return {
            "platform": "netease",
            "status": "ok",
            "account_id": info.get("id", ""),
            "username": info.get("name", ""),
            "account_details": info.get("account_details", {}),
            "message": "浏览器登录成功，网易号登录态已生效",
        }

    def run(
        self,
        *,
        headless: bool = True,
        on_publish_check: Callable[[], None] | None = None,
    ) -> dict:
        """核验当前账号。显式请求发文检查时，通知调用方并在同一浏览器中只读打开发文页。"""
        from mulpubcli.browser import PlaywrightLoginer

        target = self.destination
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, name = tempfile.mkstemp(
            prefix=".netease-login-", suffix=".json", dir=target.parent
        )
        os.close(fd)
        staged = Path(name)
        staged.unlink()
        self.destination = staged
        verified = None

        def login_and_check(page, browser, ctx):
            nonlocal verified
            human = self._perform(page, browser, ctx)
            self._check_cancelled()
            if not human and on_publish_check is not None and staged.is_file():
                verified = self._verify_credential(staged)
                self._check_cancelled()
                if verified["status"] == "ok":
                    on_publish_check()
                    verified["message"] = publish_access_message(page, verified)
            return human

        try:
            browser_options = {"storage_state_dir": target.parent}
            if self.fresh_browser:
                browser_options["profile_name"] = None
            loginer = PlaywrightLoginer(**browser_options)
            try:
                self._check_cancelled()
                result = loginer.login(
                    _LOGIN_URL,
                    login_and_check,
                    headless=headless,
                    wait_after_auto_ms=0,
                    wait_between_checks_ms=1000,
                    max_human_wait_ms=300_000,
                    viewport=(1360, 900),
                )
            except _MobileVerificationRequired:
                return {
                    "platform": "netease",
                    "status": "need_human",
                    "kind": "verification_required",
                    "message": MOBILE_LOGIN_MESSAGE,
                }
            except _LoginPageError as exc:
                return {"platform": "netease", "status": "failed", "message": str(exc)}
            if result.status == "need_human":
                return {
                    "platform": "netease",
                    "status": "need_human",
                    "message": "请前往网易号官网完成安全验证，再回到此处重新登录",
                }
            exported = {"platform": "netease", "message": result.message}
            if result.status != "ok":
                exported["status"] = result.status
                return exported
            if not staged.is_file():
                return {
                    "platform": "netease",
                    "status": "failed",
                    "message": "浏览器未导出网易登录凭证",
                }
            if verified is None:
                verified = self._verify_credential(staged)
            if self.cancel_event is not None and self.cancel_event.is_set():
                return {"platform": "netease", "status": "failed", "message": "已取消本次网易登录"}
            if verified["status"] == "ok":
                os.replace(staged, target)
            return verified
        finally:
            self.destination = target
            staged.unlink(missing_ok=True)


def _allowed(domain: str) -> bool:
    """是否网易号允许的 Cookie 目标域名，与 cookies 模块一致。"""
    d = domain.lstrip('.')
    return d == '163.com' or d.endswith('.163.com')


def _convert(playwright_cookies) -> list[dict]:
    """把 Playwright context.cookies() 规约为项目凭证记录。"""
    out = []
    for c in playwright_cookies:
        domain = c.get('domain', '')
        if not isinstance(domain, str) or '.' not in domain:
            continue
        out.append({
            'name': c['name'], 'value': c['value'], 'domain': domain,
            'path': c.get('path', '/'), 'secure': bool(c.get('secure')),
            'expires': c.get('expires', -1),
            'domain_specified': True, 'domain_initial_dot': domain.startswith('.'),
            'path_specified': bool(c.get('path')),
        })
    return out


__all__ = ['NeteaseLogin']
