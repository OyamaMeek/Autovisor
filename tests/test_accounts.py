import configparser
import tempfile
import unittest
from pathlib import Path

from modules.configs import Config, ConfigError
from modules.utils import clear_cookies, load_cookies, save_cookies


ROOT = Path(__file__).resolve().parents[1]


class AccountTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "config.ini"
        self.ini = configparser.ConfigParser(interpolation=None)
        self.ini.read(ROOT / "config.macos.ini.example", encoding="utf-8")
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
