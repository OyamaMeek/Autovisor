import os
import unittest
from unittest.mock import AsyncMock, patch

from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright

from modules import course_runner
from modules.course_runner import (
    CATALOG_LOAD_TIMEOUT_SECONDS,
    CatalogLoadError,
    is_exam_url,
)
from modules.lesson_navigation import FUSION_CATALOG, LEGACY_CATALOG, WISDOM_CATALOG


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


class _FakePage:
    def __init__(self, url: str = ""):
        self.url = url


class CatalogDetectionTests(unittest.IsolatedAsyncioTestCase):
    def test_identifies_exam_urls_without_matching_video_courses(self):
        exam_urls = (
            "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html#/webExamList?recruitId=abc",
            "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html#/webExamList/dohomework/1/2/3/4/5/6",
            "https://onlineexamh5.zhihuishu.com/stuExamWeb.html#/webExamList",
        )
        video_urls = (
            "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123",
            "https://studywisdomh5.zhihuishu.com/study?id=123",
            "https://fusioncourseh5.zhihuishu.com/study?id=123",
            "https://hike.zhihuishu.com/course/123",
        )
        for url in exam_urls:
            with self.subTest(exam_url=url):
                self.assertTrue(is_exam_url(url))
        for url in video_urls:
            with self.subTest(video_url=url):
                self.assertFalse(is_exam_url(url))

    def test_catalog_load_timeout_is_extended_to_60_seconds(self):
        self.assertEqual(CATALOG_LOAD_TIMEOUT_SECONDS, 60)

    async def test_exam_url_fails_immediately_with_clear_hint(self):
        exam_url = "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html#/webExamList?recruitId=abc"
        page = _FakePage(exam_url)
        with patch.object(
            course_runner, "detect_catalog", new=AsyncMock()
        ) as detect, patch.object(
            course_runner, "has_visible_verification", new=AsyncMock(return_value=False)
        ):
            with self.assertRaises(CatalogLoadError) as ctx:
                await course_runner.detect_catalog_after_verification(page, exam_url)
        detect.assert_not_awaited()
        self.assertEqual(ctx.exception.reason, "exam_url")
        self.assertIn("--answer-exam", ctx.exception.hint)
        self.assertIn("[course-url]", ctx.exception.hint)

    async def test_catalog_timeout_waits_full_extended_window_and_gives_actionable_hint(self):
        course_url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        page = _FakePage(course_url)
        clock = iter([0.0, 10.0, 30.0, 59.5, 60.0])

        with patch.object(
            course_runner.time, "monotonic", side_effect=lambda: next(clock)
        ), patch.object(
            course_runner, "has_visible_verification", new=AsyncMock(return_value=False)
        ), patch.object(
            course_runner,
            "detect_catalog",
            new=AsyncMock(side_effect=RuntimeError("timeout")),
        ) as detect:
            with self.assertRaises(CatalogLoadError) as ctx:
                await course_runner.detect_catalog_after_verification(page, course_url)

        self.assertEqual(detect.await_count, 3)
        self.assertEqual(detect.await_args_list[-1].kwargs["timeout_ms"], 500)
        self.assertEqual(ctx.exception.reason, "timeout")
        self.assertIn("60 秒", ctx.exception.hint)
        self.assertIn("[course-url]", ctx.exception.hint)

    async def test_catalog_timeout_on_login_page_hints_relogin(self):
        login_url = "https://login.zhihuishu.com/?origin=zhs"
        page = _FakePage(login_url)
        clock = iter([0.0, 61.0])

        with patch.object(
            course_runner.time, "monotonic", side_effect=lambda: next(clock)
        ), patch.object(
            course_runner, "has_visible_verification", new=AsyncMock(return_value=False)
        ):
            with self.assertRaises(CatalogLoadError) as ctx:
                await course_runner.detect_catalog_after_verification(page, login_url)

        self.assertIn("登录页", ctx.exception.hint)

    async def test_verification_resets_catalog_deadline_and_recovers(self):
        course_url = "https://studyvideoh5.zhihuishu.com/stuStudy?recruitAndCourseId=123"
        page = _FakePage(course_url)
        # First pass starts at 0.0; verification resolves at 55.0 and resets deadline to 115.0;
        # next check at 80.0 still has 35s left and succeeds.
        clock = iter([0.0, 55.0, 80.0])

        with patch.object(
            course_runner.time, "monotonic", side_effect=lambda: next(clock)
        ), patch.object(
            course_runner, "has_visible_verification", new=AsyncMock(return_value=True)
        ), patch.object(
            course_runner, "wait_until_verification_hidden", new=AsyncMock()
        ) as wait_verify, patch.object(
            course_runner, "detect_catalog", new=AsyncMock(return_value=WISDOM_CATALOG)
        ) as detect:
            catalog = await course_runner.detect_catalog_after_verification(page, course_url)

        self.assertIs(catalog, WISDOM_CATALOG)
        wait_verify.assert_awaited_once()
        detect.assert_awaited_once()


@unittest.skipUnless(os.environ.get("AUTOVISOR_TEST_BROWSER") == "1", "需要显式启用真实浏览器测试")
class BrowserCourseDialogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        playwright = await async_playwright().start()
        self.addAsyncCleanup(playwright.stop)
        browser = await playwright.chromium.launch(channel="chrome")
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()

    async def test_fusion_result_overlay_does_not_block_next_lesson(self):
        await self.page.set_content('''
            <button class="chapter-item" onclick="this.textContent = '已选中'">课时</button>
            <div class="video-main">
                <div class="el-overlay-dialog" role="dialog" style="position: fixed; inset: 0">
                    <div class="ai-class-exercise-dialog">
                        <div class="ai-class-exercise-dialog-header">
                            <img class="header-icon" width="30" height="30" alt="关闭"
                                onclick="this.closest('.el-overlay-dialog').remove()">
                        </div>
                        <div class="ques-list"><div class="item">
                            <span class="correct-ops">正确答案 A</span>
                        </div></div>
                        <div class="el-dialog__footer"><button class="el-button is-finish">已作答</button></div>
                    </div>
                </div>
            </div>
        ''')
        lesson = self.page.locator(".chapter-item")
        self.assertTrue(await course_runner._click_lesson(
            self.page, lesson, FUSION_CATALOG, "5/29", _Logger()
        ))
        self.assertEqual(await lesson.inner_text(), "已选中")
        self.assertEqual(await self.page.locator(".el-overlay-dialog").count(), 0)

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
