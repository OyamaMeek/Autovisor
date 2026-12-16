import configparser
import tempfile
import unittest
from pathlib import Path

from modules.configs import Config, ConfigError
from modules.utils import clear_cookies, load_cookies, save_cookies
from tests.test_config import CONFIG


ROOT = Path(__file__).resolve().parents[1]


class NumberedAccountTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.ini"
        self.ini = configparser.ConfigParser(interpolation=None)
        self.ini.read_string(CONFIG)
        self.ini.remove_section("user-account")
        self.ini.remove_section("course-url")
        for number in range(5, 0, -1):
            self.ini[f"user-account:{number}"] = {
                "active": "1" if number in (2, 5) else "0",
                "username": f"00{number}", "password": "a%=b",
                "school": "浙江大学" if number == 2 else "",
            }
            self.ini[f"course-url:{number}"] = {
                "URL1": f"https://studyvideoh5.zhihuishu.com/{number}",
                "URL2": "", "URL6": f"https://studyvideoh5.zhihuishu.com/{number}/extra",
            }

    def load(self):
        with self.path.open("w", encoding="utf-8") as file:
            self.ini.write(file)
        return Config(self.path, ROOT / "data/mirrors.json").enabled_accounts()

    def test_templates_offer_five_separate_course_lists(self):
        for name in ("config.ini.example", "config.macos.ini.example"):
            ini = configparser.ConfigParser()
            ini.read(ROOT / name, encoding="utf-8")
            with self.subTest(template=name):
                self.assertEqual([ini[f"user-account:{i}"]["active"] for i in range(1, 6)],
                                 ["1", "0", "0", "0", "0"])
                for number in range(1, 6):
                    self.assertTrue({"username", "password", "school"} <= set(ini[f"user-account:{number}"]))
                    self.assertEqual(len(ini[f"course-url:{number}"]), 5)

    def test_enabled_accounts_run_in_number_order_with_only_their_own_courses(self):
        accounts = self.load()
        self.assertEqual([account.username for account in accounts], ["002", "005"])
        self.assertNotEqual(accounts[0].cookie_filename, accounts[1].cookie_filename)
        self.assertEqual(accounts[0].login_url, "https://login.zhihuishu.com/?origin=zhs")
        self.assertEqual(accounts[1].login_url, "https://passport.zhihuishu.com/login")
        for number, account in zip((2, 5), accounts):
            self.assertEqual(account.password, "a%=b")
            self.assertEqual(account.course_urls, [
                f"https://studyvideoh5.zhihuishu.com/{number}",
                f"https://studyvideoh5.zhihuishu.com/{number}/extra",
            ])

    def test_cannot_borrow_another_accounts_courses(self):
        self.ini["course-url:5"] = {}
        self.assertEqual(self.load()[1].course_urls, [])
        self.ini.remove_section("course-url:5")
        with self.assertRaisesRegex(ConfigError, "course-url:5"):
            self.load()

    def test_no_enabled_account_or_invalid_switch(self):
        self.ini["user-account:2"]["active"] = "0"
        self.ini["user-account:5"]["active"] = "0"
        with self.assertRaisesRegex(ConfigError, "没有启用"):
            self.load()
        for value in ("", "True", "2", "备用"):
            with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "user-account:3.*active"):
                self.ini["user-account:3"]["active"] = value
                self.load()


class AccountTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.ini"
        self.ini = configparser.ConfigParser(interpolation=None)
        self.ini.read_string(CONFIG)
        self.ini["user-account"] = {"username": "13800000000", "password": "phone"}
        self.ini["user-account:学校"] = {
            "username": "00123", "password": "50%=abc", "school": "浙江大学",
        }

    def read_config(self, active=None):
        if active is not None:
            self.ini["user-account"]["active"] = active
        with self.path.open("w", encoding="utf-8") as file:
            self.ini.write(file)
        return Config(self.path, ROOT / "data/mirrors.json")

    def test_selects_one_account_until_restart(self):
        student = self.read_config(" 学校 ")
        self.assertEqual((student.username, student.password, student.school), ("00123", "50%=abc", "浙江大学"))
        self.assertEqual(student.login_url, "https://login.zhihuishu.com/?origin=zhs")
        self.ini["course-option"]["limitSpeed"] = "1.2"
        phone = self.read_config("")
        self.assertEqual(student.limitSpeed, 1.2)
        self.assertEqual(student.username, "00123")
        self.assertEqual((phone.username, phone.password, phone.school), ("13800000000", "phone", ""))
        self.assertEqual(phone.login_url, "https://passport.zhihuishu.com/login")

    def test_unknown_account_stops_before_login(self):
        with self.assertRaisesRegex(ConfigError, "user-account:不存在"):
            self.read_config("不存在")

    def test_existing_chrome_cannot_override_named_account(self):
        self.ini["browser-option"]["attachExistingChrome"] = "True"
        self.assertTrue(self.read_config().attach_existing_chrome)
        with self.assertRaisesRegex(ConfigError, "attachExistingChrome"):
            self.read_config("学校")

    def test_manual_accounts_do_not_inherit_credentials_or_share_cookies(self):
        self.ini["user-account:甲"] = {"username": "", "password": ""}
        self.ini["user-account:乙"] = {"username": "", "password": ""}
        self.assertEqual(self.read_config().cookie_filename, "cookies.json")
        first = self.read_config("甲")
        self.assertEqual((first.username, first.password, first.school), ("", "", ""))
        first_path = self.path.parent / first.cookie_filename
        second_path = self.path.parent / self.read_config("乙").cookie_filename
        cookies = [{"name": "session", "value": "a", "domain": ".zhihuishu.com", "path": "/"}]
        save_cookies(cookies, first_path)
        self.assertIsNone(load_cookies(second_path))
        save_cookies(cookies, second_path)
        clear_cookies(second_path)
        self.assertEqual(load_cookies(self.path.parent / self.read_config("甲").cookie_filename), cookies)
        self.assertEqual(self.read_config("").cookie_filename, "cookies.json")

    def test_replacing_account_under_same_alias_uses_fresh_cookies(self):
        original = self.read_config("学校").cookie_filename
        self.assertRegex(original, r"^cookies-[0-9a-f]+\.json$")
        self.ini["user-account:学校"]["password"] = "changed"
        self.assertEqual(self.read_config().cookie_filename, original)
        for field in ("school", "username"):
            with self.subTest(field=field):
                section = self.ini["user-account:学校"]
                old_value = section[field]
                section[field] += "2"
                self.assertNotEqual(self.read_config().cookie_filename, original)
                section[field] = old_value
