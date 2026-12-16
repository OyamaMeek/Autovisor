# encoding=utf-8
import configparser
from copy import copy
import hashlib
import json
import os
import re
import sys


class ConfigError(Exception):
    pass


def get_account_sections(config: configparser.ConfigParser) -> list[tuple[str, str]]:
    accounts = []
    if config.has_section("user-account"):
        if any(section.startswith("course-url:") for section in config.sections()):
            raise ConfigError("请将旧版 [user-account] 和 [course-url] 一起改为同编号的配置段。")
        active = config.get("user-account", "active", raw=True, fallback="").strip()
        section = f"user-account:{active}" if active else "user-account"
        accounts.append((section, "course-url"))
    else:
        for number in range(1, 6):
            section = f"user-account:{number}"
            if not config.has_section(section):
                continue
            active = config.get(section, "active", raw=True, fallback="").strip()
            if active not in ("0", "1"):
                raise ConfigError(f"[{section}] 的 active 只能填 1（启用）或 0（停用）。")
            if active == "1":
                accounts.append((section, f"course-url:{number}"))
    if not accounts:
        raise ConfigError("没有启用的账号，请在需要运行的账号段设置 active = 1。")
    for section, courses in accounts:
        if not config.has_section(section):
            raise ConfigError(f"找不到账号配置段 [{section}]，请检查 [user-account] 的 active 设置。")
        if not config.has_section(courses):
            raise ConfigError(f"[{section}] 缺少课程配置段 [{courses}]。")
        for field in ("username", "password"):
            if not config.has_option(section, field):
                raise ConfigError(f"[{section}] 缺少 {field}，手动登录时请保留该项并留空。")
    return accounts


class Config:
    def __init__(self, config_path=None, mirrors_path=None):
        self.config_path = config_path
        self.login_url = "https://passport.zhihuishu.com/login"
        if config_path:
            self._config = configparser.ConfigParser()
            # 用户常量
            self._read_config()
            self.driver = self.get_driver()
            # 浏览器选项
            self.exe_path = self._config.get('browser-option', 'EXE_PATH', raw=True)
            self.attach_existing_chrome = self.get_bool_field('browser-option', 'attachExistingChrome', fallback=False)
            self.cdp_url = self._config.get('browser-option', 'cdpUrl', raw=True, fallback='http://127.0.0.1:9222').strip()
            # 脚本选项
            self.enableAutoCaptcha = self.get_bool_field('script-option', 'enableAutoCaptcha')
            self.enableHideWindow = self.get_bool_field('script-option', 'enableHideWindow')
            self.deepseek_api_key = self._config.get("deepseek", "api_key", raw=True, fallback="").strip()
            # 课程选项
            self.soundOff = self.get_bool_field('course-option', 'soundOff', fallback=True)
            self.course_match_rule = re.compile("https://[-A-Za-z0-9+&@#/%?=~_|!:,.;]+[-A-Za-z0-9+&@#/%=~_|]")
            self._accounts = get_account_sections(self._config)
            self._select_account(*self._accounts[0])
        # 登录
        self.block_js = '''return document.getElementsByClassName("yidun_jigsaw")[0].src'''
        self.bg_js = '''return document.getElementsByClassName("yidun_bg-img")[0].src'''
        # 弹窗
        self.pop_js = '''document.getElementsByClassName("iconfont iconguanbi")[0].click();'''

        self.mirrors = self._read_mirrors(mirrors_path)

    def _select_account(self, section: str, courses: str) -> None:
        self.account_section = section
        self.course_section = courses
        self.username = self._config.get(section, 'username', raw=True)
        self.password = self._config.get(section, 'password', raw=True)
        self.school = self._config.get(section, 'school', raw=True, fallback='').strip()
        self.login_url = ("https://login.zhihuishu.com/?origin=zhs" if self.school
                          else "https://passport.zhihuishu.com/login")
        self.cookie_filename = "cookies.json"
        if section != "user-account":
            if self.attach_existing_chrome:
                raise ConfigError("现有 Chrome 会复用浏览器登录状态，指定账号时请将 attachExistingChrome 设为 False。")
            identity = json.dumps([os.path.realpath(self.config_path), section, self.school, self.username])
            digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
            self.cookie_filename = f"cookies-{digest}.json"
        self.course_urls = self.get_course_urls()

    def enabled_accounts(self) -> list["Config"]:
        accounts = [self]
        for section, courses in self._accounts[1:]:
            account = copy(self)
            account._select_account(section, courses)
            accounts.append(account)
        return accounts

    def _read_config(self) -> None:
        if not os.path.isfile(self.config_path):
            raise ConfigError(f"未找到配置文件: {self.config_path}")
        try:
            self._config.read(self.config_path, encoding='utf-8-sig')
        except UnicodeDecodeError:
            self._config.read(self.config_path, encoding='gbk')
        required_sections = {"browser-option", "script-option", "course-option"}
        missing_sections = required_sections - set(self._config.sections())
        if missing_sections:
            raise ConfigError(
                f"配置文件缺少必要配置段: {', '.join(sorted(missing_sections))}"
            )

    def _read_mirrors(self, mirrors_path=None) -> dict:
        if not mirrors_path:
            if self.config_path:
                base_dir = os.path.dirname(self.config_path)
            elif getattr(sys, "frozen", False):
                base_dir = os.path.dirname(sys.executable)
            else:
                base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            mirrors_path = os.path.join(base_dir, "data", "mirrors.json")
        if not os.path.isfile(mirrors_path):
            raise ConfigError(f"未找到镜像配置文件: {mirrors_path}")
        try:
            with open(mirrors_path, "r", encoding="utf-8-sig") as file:
                mirrors = json.load(file)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ConfigError(f"镜像配置文件无效: {mirrors_path}") from error
        if not isinstance(mirrors, dict):
            raise ConfigError("镜像配置文件必须是 JSON 对象")
        mirrors = {str(name): str(url).strip() for name, url in mirrors.items() if str(url).strip()}
        if not mirrors:
            raise ConfigError("镜像配置文件至少需要配置一个镜像源")
        return mirrors

    def get_driver(self) -> str:
        driver = self._config.get('browser-option', 'driver', raw=True)
        if not driver:
            driver = "edge"
        return driver.lower()

    def get_bool_field(self, section: str, option: str, fallback: bool = False) -> bool:
        field = self._config.get(section, option, raw=True, fallback=str(fallback)).strip().lower()
        if field == "true":
            return True
        else:
            return False

    def get_course_urls(self) -> list:
        course_urls = []
        for _option in self._config.options(self.course_section):
            course_url = self._config.get(self.course_section, _option, raw=True)
            if not course_url.strip():
                continue
            matched = re.findall(self.course_match_rule, course_url)
            if not matched:
                print(f"\"{course_url.strip()}\"\n不是一个有效网址,将忽略该网址.")
                continue
            course_urls.append(course_url)
        return course_urls

    # @property修饰器可设置属性
    # 这样写可实时响应配置变化
    def _safe_get_float(self, section: str, option: str, default: float = 0.0) -> float:
        try:
            value = self._config.get(section, option, raw=True, fallback='').strip()
            if not value:
                return default
            return float(value)
        except (ValueError, configparser.Error):
            return default

    @property
    def limitMaxTime(self) -> float:
        self._read_config()
        return self._safe_get_float('course-option', 'limitMaxTime', 0.0)

    @property
    def limitSpeed(self) -> float:
        self._read_config()
        speed = self._safe_get_float('course-option', 'limitSpeed', 1.5)
        return min(max(speed, 0.5), 1.8)
