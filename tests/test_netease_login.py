"""网易浏览器登录只在 HTTP 核验通过后替换已有凭证。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from mulpubcli.browser import LoginResult
from mulpubcli.http import HTTPFailure
from mulpubcli.http import iter_cookies
from mulpubcli.platforms.netease.client import NeteaseWeb
from mulpubcli.platforms.netease.login import NeteaseLogin


class NeteaseLoginTests(unittest.TestCase):
    def test_cancel_after_submit_stops_confirmation_and_keeps_prior_credential(self):
        from threading import Event

        with TemporaryDirectory() as root:
            target = Path(root) / "netease.json"
            target.write_text("previous")
            stop = Event()
            login = NeteaseLogin("test", "test", target, on_submitted=stop.set, cancel_event=stop)
            frame = Mock(url="https://reg.163.com/login")
            page = Mock(url="https://mp.163.com/login.html", frames=[frame])
            ctx = Mock()
            ctx.cookies.return_value = []

            def visit(_url, perform, **_kwargs):
                perform(page, None, ctx)
                self.fail("cancelled confirmation continued")

            with patch("mulpubcli.browser.PlaywrightLoginer.login", side_effect=visit):
                result = login.run()
            self.assertIn("取消", result["message"])
            self.assertNotEqual(result["status"], "ok")
            self.assertEqual(target.read_text(), "previous")
            frame.eval_on_selector_all.assert_not_called()

    def test_official_mobile_verification_page_takes_priority_over_old_login_signals(self):
        with TemporaryDirectory() as root:
            dest = Path(root) / "netease.json"
            dest.write_text("previous", encoding="utf-8")
            login = NeteaseLogin("fixture", "fixture", dest)
            page = Mock(url="https://mp.163.com/verify.html")
            page.evaluate.return_value = "mobile"
            def visit(_url, perform, **_kwargs):
                return LoginResult(status="need_human" if perform(page, None, Mock()) else "ok")
            with patch("mulpubcli.browser.PlaywrightLoginer.login", side_effect=visit), patch.object(
                login, "_has_authenticated_cookies", return_value=True
            ), patch.object(login, "_capture_after_login", return_value=True):
                result = login.run()
            self.assertEqual(result["status"], "need_human")
            self.assertIn("短信", result["message"])
            self.assertIn("网易号官网", result["message"])
            self.assertEqual(dest.read_text(), "previous")
            page.click.assert_not_called()

    def test_manual_login_checks_editor_after_confirming_the_bound_account(self):
        for screen, expected in (("editor", "编辑器已打开"), ("mobile", "短信"), ("unavailable", "未能确认")):
            with self.subTest(screen=screen), TemporaryDirectory() as root:
                from playwright.sync_api import TimeoutError as PlaywrightTimeout
                dest = Path(root) / "netease.json"
                login = NeteaseLogin("fixture", "fixture", dest, account_id="owner")
                page, client = Mock(), Mock()
                order = []
                def perform(*_args):
                    login.destination.write_text("verified", encoding="utf-8")
                    return False
                def visit(_url, callback, **_kwargs):
                    callback(page, None, Mock())
                    return LoginResult(status="ok")
                def account():
                    order.append("account")
                    return {"id": "owner", "account_details": {"today_published": 1, "daily_publish_limit": 6}}
                client.account.side_effect = account
                page.wait_for_function.return_value.json_value.return_value = screen
                if screen == "unavailable":
                    page.goto.side_effect = PlaywrightTimeout("private browser diagnostics")
                with patch("mulpubcli.browser.PlaywrightLoginer.login", side_effect=visit), patch.object(
                    login, "_perform", side_effect=perform
                ), patch.object(NeteaseWeb,"load",return_value=client):
                    result = login.run(on_publish_check=lambda: order.append("editor"))
                self.assertEqual(order, ["account", "editor"])
                self.assertEqual(result["status"], "ok")
                self.assertIn(expected, result["message"])
                self.assertIn("1/6", result["message"])
                self.assertNotIn("private", result["message"])
                self.assertEqual(dest.read_text(), "verified")
                self.assertEqual(page.goto.call_args.args[0], "https://mp.163.com/subscribe_v4/index.html#/article-publish")
                page.click.assert_not_called()
                page.fill.assert_not_called()

    def test_account_reports_publish_quota_from_verified_response(self):
        client = NeteaseWeb.__new__(NeteaseWeb)
        client._authenticated = lambda: True
        client.http = Mock()
        client.http.json.return_value = {'code': 1, 'data': {
            'wemediaId': 'creator_id', 'tname': '作者', 'articleCount': 8,
            'todayPubCount': 2, 'maxDailyPublishCount': 6,
        }}
        client.wemedia_id = ''
        client.tname = ''
        client.path = None
        info = client.account()
        self.assertEqual(info['account_details'], {
            'article_count': 8, 'today_published': 2, 'daily_publish_limit': 6,
        })

    def test_editor_is_not_opened_if_identity_is_unconfirmed(self):
        for reason in ("phone", "mismatch"):
            with self.subTest(reason=reason), TemporaryDirectory() as root:
                target = Path(root) / "netease.json"
                target.write_text("previous", encoding="utf-8")
                login = NeteaseLogin("fixture", "fixture", target, account_id="expected")
                client, notify, page = Mock(), Mock(), Mock()
                if reason == "phone":
                    client.account.side_effect = HTTPFailure("private", kind="verification_required", code=100030)
                else:
                    client.account.return_value = {"id": "another-account"}
                def visit(_url, perform, **_kwargs):
                    login.destination.write_text("provisional", encoding="utf-8")
                    perform(page, None, Mock())
                    return LoginResult(status="ok")
                with patch("mulpubcli.browser.PlaywrightLoginer.login", side_effect=visit), patch.object(
                    login, "_perform", return_value=False
                ), patch.object(NeteaseWeb, "load", return_value=client):
                    result = login.run(on_publish_check=notify)
                self.assertEqual(result["status"], "need_human" if reason == "phone" else "failed")
                self.assertIn("手机" if reason == "phone" else "不一致", result["message"])
                self.assertNotIn("private", result["message"])
                self.assertEqual(target.read_text(), "previous")
                notify.assert_not_called()
                page.goto.assert_not_called()

    def test_export_keeps_parent_domain_cookies_needed_for_account(self):
        with TemporaryDirectory() as root:
            target = Path(root) / 'netease.json'
            login = NeteaseLogin('phone', 'password', target)
            cookies = [
                {'name': 'NTESwebSI', 'value': 'session', 'domain': 'mp.163.com',
                 'path': '/', 'secure': False, 'expires': -1},
                {'name': 'P_INFO', 'value': 'account', 'domain': '.163.com',
                 'path': '/', 'secure': False, 'expires': -1},
                {'name': 'S_INFO', 'value': 'sign', 'domain': '.163.com',
                 'path': '/', 'secure': False, 'expires': -1},
            ]
            context = Mock()
            context.cookies.return_value = cookies

            login._export(context)
            client = NeteaseWeb.load(target)
            try:
                names = {cookie.name for cookie in iter_cookies(client.http.session)}
            finally:
                client.close()

            self.assertEqual(names, {'NTESwebSI', 'P_INFO', 'S_INFO'})

    def test_login_progress_and_terminal_reason_match_page_evidence(self):
        from types import SimpleNamespace

        cases = (
            ("missing_frame", "failed", "登录表单", False),
            ("form_error", "failed", "提交", False),
            ("challenge", "need_human", "网易号官网", True),
            ("no_result", "failed", "确认登录", True),
        )
        for stage, status, message, submitted in cases:
            with self.subTest(stage=stage), TemporaryDirectory() as root:
                destination = Path(root) / "netease.json"
                destination.write_text("previous", encoding="utf-8")
                progress = Mock()
                login = NeteaseLogin("fixture", "fixture", destination, on_submitted=progress)
                frame = Mock(url="https://reg.163.com/")
                frame.eval_on_selector_all.return_value = int(stage == "challenge")
                if stage == "form_error":
                    frame.click.side_effect = RuntimeError("sensitive browser data")
                page = Mock(url="https://mp.163.com/login.html")
                page.frames = [] if stage == "missing_frame" else [frame]
                context = Mock()
                context.cookies.return_value = []
                ticks = iter((0, 60)) if stage == "missing_frame" else iter((0, 0, 1, 60))
                def perform(_url, callback, **kwargs):
                    human = callback(page, None, context)
                    return SimpleNamespace(status="need_human" if human else "ok", message="")
                with patch("mulpubcli.browser.PlaywrightLoginer") as browser, patch(
                    "mulpubcli.platforms.netease.login.time.monotonic", side_effect=ticks
                ):
                    browser.return_value.login.side_effect = perform
                    result = login.run()
                self.assertEqual(result["status"], status)
                self.assertIn(message, result["message"])
                self.assertNotIn("sensitive", result["message"])
                self.assertEqual(progress.call_count, int(submitted))
                self.assertEqual(destination.read_text(), "previous")

    def test_failed_verification_preserves_existing_credential(self):
        with TemporaryDirectory() as root:
            target = Path(root) / 'netease.json'
            target.write_text('existing', encoding='utf-8')
            login = NeteaseLogin('phone', 'password', target)

            def browser_login(*args, **kwargs):
                login.destination.write_text('unverified', encoding='utf-8')
                return LoginResult(status='ok')

            with patch('mulpubcli.browser.PlaywrightLoginer') as browser, \
                 patch('mulpubcli.platforms.netease.client.NeteaseWeb.load',
                       side_effect=HTTPFailure('not logged in')):
                browser.return_value.login.side_effect = browser_login
                result = login.run()

            self.assertEqual(result['status'], 'failed')
            self.assertEqual(target.read_text(encoding='utf-8'), 'existing')
            self.assertEqual(login.destination, target)
            self.assertEqual(list(Path(root).glob('.netease-login-*')), [])

    def test_verified_credential_replaces_existing_credential(self):
        with TemporaryDirectory() as root:
            target = Path(root) / 'netease.json'
            target.write_text('existing', encoding='utf-8')
            login = NeteaseLogin('phone', 'password', target)

            def browser_login(*args, **kwargs):
                login.destination.write_text('exported', encoding='utf-8')
                return LoginResult(status='ok')

            client = Mock()
            client.account.return_value = {'id': 'creator-id'}
            client.save.side_effect = lambda path: path.write_text('verified', encoding='utf-8')
            with patch('mulpubcli.browser.PlaywrightLoginer') as browser, \
                 patch('mulpubcli.platforms.netease.client.NeteaseWeb.load', return_value=client):
                browser.return_value.login.side_effect = browser_login
                result = login.run()

            self.assertEqual(result['status'], 'ok')
            self.assertEqual(result['account_id'], 'creator-id')
            self.assertEqual(target.read_text(encoding='utf-8'), 'verified')
            client.close.assert_called_once()
            self.assertEqual(login.destination, target)
            self.assertEqual(browser.return_value.login.call_args.kwargs['wait_after_auto_ms'], 0)


if __name__ == '__main__':
    unittest.main()
