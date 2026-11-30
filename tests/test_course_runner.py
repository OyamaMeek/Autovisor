import os
import unittest
from unittest.mock import AsyncMock, patch

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from modules import course_runner
from modules.lesson_navigation import LEGACY_CATALOG, WISDOM_CATALOG


class _Logger:
    def __init__(self):
        self.errors = []
        self.exceptions = []
        self.events = []

    def error(self, msg, shift=False):
        self.errors.append(msg)

    def log_exception(self, msg, exc=None, shift=False):
        self.exceptions.append((msg, exc))

    def event(self, name, **kwargs):
        self.events.append((name, kwargs))


class _Lesson:
    def __init__(self, effects):
        self.effects = list(effects)
        self.clicks = 0

    async def click(self, timeout=None):
        self.clicks += 1
        effect = self.effects.pop(0)
        if isinstance(effect, Exception):
            raise effect
        return effect


class ClickLessonTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_click_recovers_after_dismissing_late_dialog_warn(self):
        lesson = _Lesson([PlaywrightTimeoutError("dialog-warn intercepts pointer"), None])
        logger = _Logger()
        with patch.object(
            course_runner,
            "dismiss_legacy_dialogs",
            new=AsyncMock(side_effect=[False, True]),
        ) as dismiss, patch.object(
            course_runner,
            "has_visible_verification",
            new=AsyncMock(return_value=False),
        ):
            ok = await course_runner._click_lesson(
                object(), lesson, LEGACY_CATALOG, "1/59", logger
            )
        self.assertTrue(ok)
        self.assertEqual(lesson.clicks, 2)
        self.assertEqual(dismiss.await_count, 2)
        self.assertEqual(logger.errors, [])
        self.assertEqual(logger.exceptions, [])

    async def test_click_returns_false_and_logs_when_timeout_persists(self):
        lesson = _Lesson([PlaywrightTimeoutError("blocked")])
        logger = _Logger()
        with patch.object(
            course_runner,
            "dismiss_legacy_dialogs",
            new=AsyncMock(return_value=False),
        ), patch.object(
            course_runner,
            "has_visible_verification",
            new=AsyncMock(return_value=False),
        ):
            ok = await course_runner._click_lesson(
                object(), lesson, LEGACY_CATALOG, "1/59", logger
            )
        self.assertFalse(ok)
        self.assertEqual(lesson.clicks, 1)
        self.assertEqual(len(logger.errors), 1)
        self.assertEqual(len(logger.exceptions), 1)
        self.assertEqual(logger.events[0][0], "课程结果")
        self.assertEqual(logger.events[0][1]["结果"], "课时点击超时")

    async def test_non_legacy_click_recovers_after_verification_clears(self):
        lesson = _Lesson([PlaywrightTimeoutError("blocked by captcha"), None])
        logger = _Logger()
        with patch.object(
            course_runner,
            "dismiss_legacy_dialogs",
            new=AsyncMock(return_value=False),
        ) as dismiss, patch.object(
            course_runner,
            "has_visible_verification",
            new=AsyncMock(return_value=True),
        ), patch.object(
            course_runner,
            "wait_until_verification_hidden",
            new=AsyncMock(),
        ) as wait_verify:
            ok = await course_runner._click_lesson(
                object(), lesson, WISDOM_CATALOG, "1/10", logger
            )
        self.assertTrue(ok)
        self.assertEqual(lesson.clicks, 2)
        wait_verify.assert_awaited_once()
        dismiss.assert_not_awaited()


@unittest.skipUnless(os.environ.get("AUTOVISOR_TEST_BROWSER") == "1", "需要显式启用真实浏览器测试")
class BrowserCourseDialogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        playwright = await async_playwright().start()
        self.addAsyncCleanup(playwright.stop)
        browser = await playwright.chromium.launch(channel="chrome")
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()

    async def test_closes_a_legacy_notice_and_clicks_the_lesson(self):
        await self.page.set_content('''
            <button id="lesson" onclick="this.textContent = '已选中'">课时</button>
            <div class="el-dialog__wrapper dialog-warn" style="position: fixed; inset: 0">
                <button class="iconguanbi" onclick="this.parentElement.remove()">关闭</button>
            </div>
        ''')
        lesson = self.page.locator("#lesson")
        self.assertTrue(await course_runner._click_lesson(
            self.page, lesson, LEGACY_CATALOG, "1/1", _Logger()
        ))
        self.assertEqual(await lesson.inner_text(), "已选中")
        self.assertEqual(await self.page.locator(".dialog-warn").count(), 0)

    async def test_retains_protected_dialogs_and_unknown_buttons(self):
        await self.page.set_content('''
            <div class="el-dialog__wrapper dialog-warn">
                <span class="topic-item">课中题目</span>
                <button class="iconguanbi" onclick="this.parentElement.remove()">关闭</button>
            </div>
            <div class="el-dialog__wrapper dialog-read">
                <button onclick="this.parentElement.remove()">未知操作</button>
            </div>
        ''')
        self.assertFalse(await course_runner.dismiss_legacy_dialogs(self.page))
        self.assertTrue(await self.page.locator(".dialog-warn").is_visible())
        self.assertTrue(await self.page.locator(".dialog-read").is_visible())
        await self.page.locator(".topic-item").evaluate(
            "el => { el.className = 'yidun_modal'; el.textContent = '请完成安全验证'; }"
        )
        self.assertFalse(await course_runner.dismiss_legacy_dialogs(self.page))
        self.assertTrue(await self.page.locator(".yidun_modal").is_visible())


if __name__ == "__main__":
    unittest.main()
