import asyncio
import configparser
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

from playwright.async_api import async_playwright

import Autovisor
from modules.configs import Config
from modules.login import is_login_page
from modules.slider import image_to_display_point
from Autovisor import init_page
from tests.test_config import CONFIG


class LoginUrlTests(unittest.TestCase):
    def test_recognizes_current_and_legacy_login_hosts(self):
        self.assertTrue(is_login_page("https://login.zhihuishu.com/?origin=zhs"))
        self.assertTrue(is_login_page("https://passport.zhihuishu.com/login"))

    def test_rejects_authenticated_destination_hosts(self):
        self.assertFalse(is_login_page("https://www.zhihuishu.com/"))
        self.assertFalse(is_login_page("https://onlineweb.zhihuishu.com/"))

    def test_does_not_match_login_text_outside_the_hostname(self):
        self.assertFalse(is_login_page("https://example.com/login.zhihuishu.com"))

    def test_converts_opencv_point_to_display_coordinates(self):
        self.assertEqual(
            image_to_display_point((240, 120), 480, 240, 400, 200),
            (200, 100),
        )

    def test_browser_starts_maximized(self):
        args = init_page.__code__.co_consts
        self.assertIn("--start-maximized", args)
        self.assertIn("--window-position=0,0", args)
        self.assertIn(("viewport",), args)


@unittest.skipUnless(os.environ.get("AUTOVISOR_TEST_BROWSER") == "1", "需要显式启用真实浏览器测试")
class BrowserLoginTests(unittest.IsolatedAsyncioTestCase):
    async def test_identical_browser_cookies_are_saved_for_each_account(self):
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            context = await browser.new_context()
            await context.add_cookies([{
                "name": "session", "value": "shared", "domain": ".zhihuishu.com", "path": "/",
            }])
            with tempfile.TemporaryDirectory() as directory, patch.object(
                Autovisor, "logger", Autovisor.Logger(), create=True
            ):
                for name in ("first.json", "second.json"):
                    path = Path(directory) / name
                    await Autovisor.persist_login_cookies(context, path)
                    self.assertEqual(Autovisor.load_cookies(path), await context.cookies())
            await browser.close()

    async def test_configured_school_submits_student_form_and_old_config_submits_phone_form(self):
        form = """
            {verification}
            <div role="tab" id="tab-2" onclick="
                phone.hidden = phone.disabled = true;
                student.hidden = unid.disabled = false;
            ">学号登录</div>
            <form method="post" action="https://onlineweb.zhihuishu.com/">
                <input id="phone" name="mobile">
                <div id="student" hidden>
                    <input role="combobox" oninput="schools.hidden = this.value !== '浙江大学'">
                    <div id="schools" role="listbox" hidden>
                        <div role="option">浙江大学医学院</div>
                        <div role="option" onclick="school.value = this.textContent.trim(); schools.hidden = true">
                            浙江大学</div>
                    </div>
                    <input id="school" name="school" type="hidden">
                    <input id="unid" name="{student_field}" disabled>
                </div>
                <input name="password" type="password">
                <input name="agree" value="yes" type="checkbox" class="el-checkbox__original" hidden>
                <button type="submit">登录</button>
            </form>
        """
        delayed_verification = """
            <div id="ableCaptchaEl"></div>
            <script>
                document.addEventListener("change", event => {
                    if (event.target.name === "agree") {
                        setTimeout(() => {
                            window.AbleCaptcha = () => document.querySelector("form").checkValidity();
                        }, 1000);
                    }
                });
                document.addEventListener("submit", event => {
                    event.preventDefault();
                    if (AbleCaptcha()) event.target.submit();
                });
            </script>
        """
        repo = Path(__file__).resolve().parents[1]
        playwright = await async_playwright().start()
        self.addAsyncCleanup(playwright.stop)
        browser = await playwright.chromium.launch(channel="chrome", headless=True)
        self.addAsyncCleanup(browser.close)
        for school, account, student_field in (
            ("浙江大学", "0012345", "username"),
            ("浙江大学", "0012345", "unid"),
            ("", "13800000000", "unid"),
        ):
            with self.subTest(school=school, student_field=student_field), tempfile.TemporaryDirectory() as directory:
                config_path = Path(directory) / "config.ini"
                ini = configparser.ConfigParser()
                if school:
                    ini.read(repo / "config.ini.example", encoding="utf-8")
                    ini["user-account:1"]["active"] = "0"
                    ini["user-account:3"] = {
                        "active": "1", "username": account, "password": "test-password", "school": school,
                    }
                else:
                    ini.read_string(CONFIG)
                    ini["user-account"] = {"username": account, "password": "test-password"}
                with config_path.open("w", encoding="utf-8") as file:
                    ini.write(file)
                config = Config(config_path, repo / "data/mirrors.json")
                page = await browser.new_page()
                self.addAsyncCleanup(page.context.close)
                await page.route("**/*", lambda route: route.abort())
                verification = delayed_verification if student_field == "username" else ""
                await page.route(config.login_url, lambda route: route.fulfill(
                    body=form.format(student_field=student_field, verification=verification),
                    content_type="text/html; charset=utf-8",
                ))
                await page.route("https://onlineweb.zhihuishu.com/", lambda route: route.fulfill(body="received"))
                with patch.object(Autovisor, "logger", Autovisor.Logger(), create=True):
                    async with page.expect_request("https://onlineweb.zhihuishu.com/", timeout=5000) as request:
                        await asyncio.wait_for(Autovisor.auto_login(page.context, page, config), timeout=5)
                expected = {"school": [school], student_field: [account]} if school else {"mobile": [account]}
                self.assertEqual(parse_qs((await request.value).post_data), {
                    **expected, "password": ["test-password"], "agree": ["yes"],
                })


if __name__ == "__main__":
    unittest.main()
