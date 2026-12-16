import asyncio
import os
import unittest
from contextlib import suppress
from unittest import mock

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from playwright._impl._errors import Error as PlaywrightError, TargetClosedError

import Autovisor
from modules.logger import Logger


class _Logger:
    def __init__(self):
        self.warns = []
        self.errors = []
        self.debugs = []
        self.events = []
        self.exceptions = []

    def warn(self, msg, shift=False):
        self.warns.append((msg, shift))

    def error(self, msg, shift=False, with_context=True):
        self.errors.append((msg, shift))

    def debug(self, msg):
        self.debugs.append(msg)

    def event(self, name, interval=None, **fields):
        self.events.append((name, fields))

    def log_exception(self, msg, exc=None, shift=False):
        self.exceptions.append((msg, exc, shift))

    @staticmethod
    def summarize_exception(exc):
        first_line = str(exc).splitlines()[0].strip()
        return f"{type(exc).__name__}: {first_line}"


class _FakePage:
    def __init__(self, outcomes):
        self._outcomes = list(outcomes)
        self.calls = []

    async def goto(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class GotoWithRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.logger = _Logger()
        self.logger_patch = mock.patch.object(
            Autovisor, "logger", self.logger, create=True
        )
        self.sleep_patch = mock.patch.object(
            Autovisor.asyncio, "sleep", new_callable=mock.AsyncMock
        )
        self.logger_patch.start()
        self.sleep = self.sleep_patch.start()
        self.addCleanup(self.logger_patch.stop)
        self.addCleanup(self.sleep_patch.stop)

    async def test_succeeds_on_first_attempt(self):
        page = _FakePage(["ok"])
        result = await Autovisor.goto_with_retry(
            page,
            "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123",
            wait_until="commit",
            label="播放页",
        )
        self.assertEqual(result, "ok")
        self.assertEqual(len(page.calls), 1)
        self.assertEqual(
            page.calls[0][1],
            {"wait_until": "commit", "timeout": Autovisor.GOTO_TIMEOUT_MS},
        )
        self.sleep.assert_not_awaited()
        self.assertEqual(self.logger.warns, [])

    async def test_retries_on_connection_closed_and_recovers(self):
        url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        err = PlaywrightError(f"Page.goto: net::ERR_CONNECTION_CLOSED at {url}")
        page = _FakePage([err, err, "ok"])

        result = await Autovisor.goto_with_retry(
            page,
            url,
            wait_until="commit",
            label="播放页",
            max_attempts=3,
            retry_delays=(2.0, 5.0),
        )

        self.assertEqual(result, "ok")
        self.assertEqual(len(page.calls), 3)
        self.assertEqual(
            [call.args[0] for call in self.sleep.await_args_list],
            [2.0, 5.0],
        )
        self.assertEqual(len(self.logger.warns), 2)
        self.assertIn("net::ERR_CONNECTION_CLOSED", self.logger.warns[0][0])
        self.assertIn("1/2", self.logger.warns[0][0])
        self.assertIn("2/2", self.logger.warns[1][0])
        self.assertEqual(
            [name for name, _ in self.logger.events],
            ["页面加载重试", "页面加载重试"],
        )

    async def test_retries_on_timeout_error_and_recovers(self):
        url = "https://passport.zhihuishu.com/login"
        page = _FakePage([PlaywrightTimeoutError("Timeout 60000ms exceeded."), "ok"])

        result = await Autovisor.goto_with_retry(
            page,
            url,
            wait_until="domcontentloaded",
            label="登录页",
            max_attempts=3,
            retry_delays=(1.5,),
        )

        self.assertEqual(result, "ok")
        self.assertEqual(len(page.calls), 2)
        self.sleep.assert_awaited_once_with(1.5)
        self.assertIn("TIMEOUT", self.logger.warns[0][0])

    async def test_raises_page_navigation_error_after_exhausting_retries(self):
        url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        err1 = PlaywrightError(f"Page.goto: net::ERR_CONNECTION_CLOSED at {url}")
        err2 = PlaywrightError(f"Page.goto: net::ERR_CONNECTION_CLOSED at {url}")
        err3 = PlaywrightError(f"Page.goto: net::ERR_CONNECTION_CLOSED at {url}")
        page = _FakePage([err1, err2, err3])

        with self.assertRaises(Autovisor.PageNavigationError) as ctx:
            await Autovisor.goto_with_retry(
                page,
                url,
                wait_until="commit",
                label="播放页",
                max_attempts=3,
                retry_delays=(2.0, 5.0),
            )

        exc = ctx.exception
        self.assertEqual(exc.url, url)
        self.assertEqual(exc.error_code, "net::ERR_CONNECTION_CLOSED")
        self.assertEqual(exc.attempts, 3)
        self.assertIs(exc.cause, err3)
        self.assertEqual(
            [name for name, _ in self.logger.events],
            ["页面加载重试", "页面加载重试", "页面加载失败"],
        )

    async def test_does_not_retry_target_closed_error(self):
        url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        page = _FakePage([TargetClosedError("Target page, context or browser has been closed")])

        with self.assertRaises(TargetClosedError):
            await Autovisor.goto_with_retry(page, url, label="播放页")

        self.assertEqual(len(page.calls), 1)
        self.sleep.assert_not_awaited()

    async def test_does_not_retry_non_network_error(self):
        url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        page = _FakePage([PlaywrightError("Page.goto: net::ERR_INVALID_URL")])

        with self.assertRaises(PlaywrightError):
            await Autovisor.goto_with_retry(page, url, label="播放页")

        self.assertEqual(len(page.calls), 1)
        self.sleep.assert_not_awaited()


class NavigationErrorHintTests(unittest.TestCase):
    def test_connection_closed_hint_mentions_host_code_and_proxy(self):
        exc = Autovisor.PageNavigationError(
            "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123",
            "net::ERR_CONNECTION_CLOSED",
            3,
            RuntimeError("boom"),
        )
        hint = Autovisor.format_navigation_error_hint(exc)
        self.assertIn("studyvideoh5.zhihuishu.com", hint)
        self.assertIn("net::ERR_CONNECTION_CLOSED", hint)
        self.assertIn("3 次", hint)
        self.assertIn("代理/VPN", hint)

    def test_proxy_error_hint_mentions_proxy(self):
        exc = Autovisor.PageNavigationError(
            "https://studyvideoh5.zhihuishu.com/stuStudy",
            "net::ERR_PROXY_CONNECTION_FAILED",
            3,
            RuntimeError("boom"),
        )
        hint = Autovisor.format_navigation_error_hint(exc)
        self.assertIn("系统代理", hint)
        self.assertIn("*.zhihuishu.com", hint)

    def test_dns_error_hint_mentions_dns(self):
        exc = Autovisor.PageNavigationError(
            "https://studyvideoh5.zhihuishu.com/stuStudy",
            "net::ERR_NAME_NOT_RESOLVED",
            3,
            RuntimeError("boom"),
        )
        hint = Autovisor.format_navigation_error_hint(exc)
        self.assertIn("DNS", hint)

    def test_timeout_error_hint_mentions_timeout(self):
        exc = Autovisor.PageNavigationError(
            "https://studyvideoh5.zhihuishu.com/stuStudy",
            "TIMEOUT",
            3,
            RuntimeError("boom"),
        )
        hint = Autovisor.format_navigation_error_hint(exc)
        self.assertIn("超时", hint)
        self.assertIn("studyvideoh5.zhihuishu.com", hint)


class CliNavigationErrorHandlingTests(unittest.TestCase):
    def test_cli_logs_friendly_hint_on_page_navigation_error(self):
        fake_logger = mock.MagicMock()
        fake_logger.filename = "/tmp/LogTest.txt"
        fake_config = mock.MagicMock()
        fake_config.driver = "chrome"
        fake_config.exe_path = ""
        fake_config.attach_existing_chrome = False
        fake_config.username = "u"
        fake_config.password = "p"
        fake_config.enableAutoCaptcha = False
        fake_config.deepseek_api_key = ""
        fake_config.enableHideWindow = False
        fake_config.soundOff = True
        fake_config.limitSpeed = 1.5
        fake_config.limitMaxTime = 0.0
        fake_config.course_urls = [
            "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        ]
        fake_config.mirrors = {"default": "https://example.com"}
        fake_config.enabled_accounts.return_value = [fake_config]

        nav_error = Autovisor.PageNavigationError(
            fake_config.course_urls[0],
            "net::ERR_CONNECTION_CLOSED",
            3,
            PlaywrightError("Page.goto: net::ERR_CONNECTION_CLOSED"),
        )

        def _fake_asyncio_run(coro):
            coro.close()
            raise nav_error

        args = mock.MagicMock(
            config="config.ini",
            import_cookies=None,
            check_browser=False,
            check_course=None,
            answer_exam=False,
        )

        with (
            mock.patch.object(Autovisor, "parse_args", return_value=args),
            mock.patch.object(Autovisor, "print_banner"),
            mock.patch.object(Autovisor, "Logger", return_value=fake_logger),
            mock.patch.object(Autovisor.updater, "check_for_update"),
            mock.patch.object(Autovisor.installer, "validate_python_version"),
            mock.patch.object(Autovisor, "Config", return_value=fake_config),
            mock.patch.object(Autovisor.asyncio, "run", side_effect=_fake_asyncio_run),
        ):
            code = Autovisor.cli()

        self.assertEqual(code, 1)
        fake_logger.log_exception.assert_called_once_with(
            "页面加载失败，已达到最大重试次数.", nav_error.cause, shift=True
        )
        fake_logger.error.assert_called_once_with(
            Autovisor.format_navigation_error_hint(nav_error)
        )
        fake_logger.save.assert_called_once()

    def _build_cli_mocks(self, course_urls):
        fake_logger = mock.MagicMock()
        fake_logger.filename = "/tmp/LogTest.txt"
        fake_config = mock.MagicMock()
        fake_config.driver = "chrome"
        fake_config.exe_path = ""
        fake_config.attach_existing_chrome = False
        fake_config.username = "u"
        fake_config.password = "p"
        fake_config.enableAutoCaptcha = False
        fake_config.deepseek_api_key = ""
        fake_config.enableHideWindow = False
        fake_config.soundOff = True
        fake_config.limitSpeed = 1.5
        fake_config.limitMaxTime = 0.0
        fake_config.course_urls = list(course_urls)
        fake_config.mirrors = {"default": "https://example.com"}
        fake_config.enabled_accounts.return_value = [fake_config]
        args = mock.MagicMock(
            config="config.ini",
            import_cookies=None,
            check_browser=False,
            check_course=None,
            answer_exam=False,
        )
        return fake_logger, fake_config, args

    def test_cli_rejects_exam_only_course_urls_with_clear_hint(self):
        exam_url = "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html#/webExamList?recruitId=abc"
        fake_logger, fake_config, args = self._build_cli_mocks([exam_url])

        with (
            mock.patch.object(Autovisor, "parse_args", return_value=args),
            mock.patch.object(Autovisor, "print_banner"),
            mock.patch.object(Autovisor, "Logger", return_value=fake_logger),
            mock.patch.object(Autovisor.updater, "check_for_update"),
            mock.patch.object(Autovisor.installer, "validate_python_version"),
            mock.patch.object(Autovisor, "Config", return_value=fake_config),
            mock.patch.object(Autovisor.asyncio, "run") as run_mock,
        ):
            code = Autovisor.cli()

        self.assertEqual(code, 2)
        run_mock.assert_not_called()
        fake_logger.error.assert_called_once()
        error_msg = fake_logger.error.call_args.args[0]
        self.assertIn("--answer-exam", error_msg)
        self.assertIn("作业/考试页面链接", error_msg)
        fake_logger.save.assert_called_once()

    def test_cli_skips_exam_urls_when_video_urls_also_present(self):
        exam_url = "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html#/webExamList?recruitId=abc"
        video_url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        fake_logger, fake_config, args = self._build_cli_mocks([exam_url, video_url])

        def _fake_asyncio_run(coro):
            coro.close()
            return True

        with (
            mock.patch.object(Autovisor, "parse_args", return_value=args),
            mock.patch.object(Autovisor, "print_banner"),
            mock.patch.object(Autovisor, "Logger", return_value=fake_logger),
            mock.patch.object(Autovisor.updater, "check_for_update"),
            mock.patch.object(Autovisor.installer, "validate_python_version"),
            mock.patch.object(Autovisor, "Config", return_value=fake_config),
            mock.patch.object(Autovisor.asyncio, "run", side_effect=_fake_asyncio_run) as run_mock,
        ):
            code = Autovisor.cli()

        self.assertEqual(code, 0)
        run_mock.assert_called_once()
        self.assertEqual(fake_config.course_urls, [video_url])
        fake_logger.warn.assert_called_once()
        self.assertIn("--answer-exam", fake_logger.warn.call_args.args[0])

    def test_cli_logs_friendly_hint_on_catalog_load_error(self):
        video_url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        fake_logger, fake_config, args = self._build_cli_mocks([video_url])
        catalog_error = Autovisor.CatalogLoadError(
            "课程目录加载超时（已等待 60 秒）",
            url=video_url,
            reason="timeout",
            hint="请确认配置文件 [course-url] 填写的是课程视频播放页地址！",
        )

        def _fake_asyncio_run(coro):
            coro.close()
            raise catalog_error

        with (
            mock.patch.object(Autovisor, "parse_args", return_value=args),
            mock.patch.object(Autovisor, "print_banner"),
            mock.patch.object(Autovisor, "Logger", return_value=fake_logger),
            mock.patch.object(Autovisor.updater, "check_for_update"),
            mock.patch.object(Autovisor.installer, "validate_python_version"),
            mock.patch.object(Autovisor, "Config", return_value=fake_config),
            mock.patch.object(Autovisor.asyncio, "run", side_effect=_fake_asyncio_run),
        ):
            code = Autovisor.cli()

        self.assertEqual(code, 1)
        fake_logger.log_exception.assert_called_once_with(
            "课程目录加载失败.", catalog_error, shift=True
        )
        fake_logger.error.assert_called_once_with(catalog_error.hint)
        fake_logger.save.assert_called_once()


@unittest.skipUnless(os.environ.get("AUTOVISOR_TEST_BROWSER") == "1", "需要显式启用真实浏览器测试")
class BrowserNavigationRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_retries_a_timed_out_http_navigation(self):
        requests = 0

        async def handle_request(reader, writer):
            nonlocal requests
            try:
                request = await reader.readuntil(b"\r\n\r\n")
                if request.startswith(b"GET /retry-test HTTP/"):
                    requests += 1
                    if requests == 1:
                        await asyncio.sleep(2)
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n"
                    b"Content-Length: 9\r\nCache-Control: no-store\r\n"
                    b"Connection: close\r\n\r\n<p>OK</p>"
                )
                await writer.drain()
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(handle_request, "127.0.0.1", 0)
        async with server, async_playwright() as playwright:
            async with await playwright.chromium.launch(channel="chrome") as browser:
                page = await browser.new_page()
                port = server.sockets[0].getsockname()[1]
                with mock.patch.object(Autovisor, "logger", Logger(), create=True):
                    response = await Autovisor.goto_with_retry(
                        page,
                        f"http://127.0.0.1:{port}/retry-test",
                        wait_until="domcontentloaded",
                        timeout=1500,
                    )
                self.assertEqual(response.status, 200)
                self.assertEqual(await page.locator("p").inner_text(), "OK")
                self.assertEqual(requests, 2)


if __name__ == "__main__":
    unittest.main()
