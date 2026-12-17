# encoding=utf-8
import argparse
import asyncio
import ctypes
import os
import platform
import sys
import time
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, Page, Playwright, TimeoutError, async_playwright
from playwright._impl._errors import TargetClosedError

from modules import installer, updater
from modules.banner import print_banner
from modules.browser import create_browser_session
from modules.configs import Config, ConfigError
from modules.course_runner import (
    CatalogLoadError,
    CourseOutcome,
    detect_catalog_after_verification,
    format_exam_url_hint,
    is_exam_url,
    run_course,
)
from modules.diagnostics import check_browser, check_course
from modules.exam_answering import watch_exam_pages
from modules.login import (
    LOGIN_PASSWORD_SELECTOR,
    LOGIN_STUDENT_ID_SELECTOR,
    LOGIN_SUBMIT_SELECTOR,
    LOGIN_USERNAME_SELECTOR,
    accept_login_terms,
    is_login_page,
    select_login_school,
    wait_for_login_complete,
)
from modules.captcha import solve_auto_captcha
from modules.logger import Logger
from modules.slider import slider_verify
from modules.tasks import (
    play_video,
    skip_questions,
    task_monitor,
    video_optimize,
    wait_for_verify,
)
from modules.utils import (
    clear_cookies,
    get_runtime_path,
    hide_window,
    load_cookies,
    optimize_page,
    save_cookies,
)
from modules.version import __version__

COOKIE_PATH = get_runtime_path("data", "cookies.json")
ZHS_COOKIE_URLS = [
    "https://www.zhihuishu.com",
    "https://passport.zhihuishu.com",
    "https://onlineweb.zhihuishu.com",
    "https://studyvideoh5.zhihuishu.com",
    "https://studywisdomh5.zhihuishu.com",
    "https://fusioncourseh5.zhihuishu.com",
    "https://hike.zhihuishu.com",
]


_saved_cookies = None

GOTO_MAX_ATTEMPTS = 3
GOTO_RETRY_DELAYS = (2.0, 5.0)
GOTO_TIMEOUT_MS = 60_000
RETRYABLE_GOTO_ERRORS = (
    "net::ERR_CONNECTION_CLOSED",
    "net::ERR_CONNECTION_RESET",
    "net::ERR_CONNECTION_TIMED_OUT",
    "net::ERR_CONNECTION_REFUSED",
    "net::ERR_CONNECTION_ABORTED",
    "net::ERR_TIMED_OUT",
    "net::ERR_NETWORK_CHANGED",
    "net::ERR_INTERNET_DISCONNECTED",
    "net::ERR_NAME_NOT_RESOLVED",
    "net::ERR_PROXY_CONNECTION_FAILED",
    "net::ERR_TUNNEL_CONNECTION_FAILED",
    "net::ERR_SSL_PROTOCOL_ERROR",
    "net::ERR_EMPTY_RESPONSE",
    "net::ERR_HTTP2_PROTOCOL_ERROR",
    "net::ERR_QUIC_PROTOCOL_ERROR",
    "net::ERR_SOCKET_NOT_CONNECTED",
    "net::ERR_ADDRESS_UNREACHABLE",
    "net::ERR_ABORTED",
)


class PageNavigationError(Exception):
    """页面导航在多次网络重试后仍失败时抛出。"""

    def __init__(self, url: str, error_code: str, attempts: int, cause: Exception):
        self.url = url
        self.error_code = error_code
        self.attempts = attempts
        self.cause = cause
        super().__init__(f"页面加载失败 ({error_code}): {url}")


def _extract_retryable_goto_error(exc: Exception) -> str | None:
    if isinstance(exc, TargetClosedError):
        return None
    if isinstance(exc, TimeoutError):
        return "TIMEOUT"
    message = str(exc)
    for code in RETRYABLE_GOTO_ERRORS:
        if code in message:
            return code
    return None


def format_navigation_error_hint(exc: PageNavigationError) -> str:
    host = urlparse(exc.url).hostname or exc.url
    if exc.error_code in {
        "net::ERR_PROXY_CONNECTION_FAILED",
        "net::ERR_TUNNEL_CONNECTION_FAILED",
    }:
        return (
            f"无法访问 {host}（{exc.error_code}，已尝试 {exc.attempts} 次）。"
            "请检查系统代理或 VPN 设置，建议关闭代理或将 *.zhihuishu.com 设为直连后重试！"
        )
    if exc.error_code == "net::ERR_NAME_NOT_RESOLVED":
        return (
            f"无法解析域名 {host}（{exc.error_code}，已尝试 {exc.attempts} 次）。"
            "请检查网络连接、DNS 或代理设置后重试！"
        )
    if exc.error_code in {
        "TIMEOUT",
        "net::ERR_TIMED_OUT",
        "net::ERR_CONNECTION_TIMED_OUT",
    }:
        return (
            f"连接 {host} 超时（{exc.error_code}，已尝试 {exc.attempts} 次）。"
            "请检查网络稳定性、代理/VPN 分流规则，或在浏览器中确认智慧树页面可正常打开后重试！"
        )
    return (
        f"访问 {host} 时网络连接中断（{exc.error_code}，已尝试 {exc.attempts} 次）。"
        "请检查代理/VPN（建议关闭或将 *.zhihuishu.com 设为直连）或切换网络后重试！"
    )


async def goto_with_retry(
    page: Page,
    url: str,
    *,
    wait_until: str = "commit",
    timeout: int | None = GOTO_TIMEOUT_MS,
    label: str = "页面",
    max_attempts: int = GOTO_MAX_ATTEMPTS,
    retry_delays: tuple[float, ...] = GOTO_RETRY_DELAYS,
):
    for attempt in range(1, max_attempts + 1):
        try:
            kwargs = {"wait_until": wait_until}
            if timeout is not None:
                kwargs["timeout"] = timeout
            return await page.goto(url, **kwargs)
        except Exception as exc:
            error_code = _extract_retryable_goto_error(exc)
            if error_code is None:
                raise
            if attempt >= max_attempts:
                logger.event(
                    "页面加载失败",
                    页面=label,
                    地址=url,
                    错误=error_code,
                    尝试次数=attempt,
                )
                raise PageNavigationError(url, error_code, attempt, exc) from exc
            delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
            logger.warn(
                f"{label}加载遇到网络异常 ({error_code})，"
                f"{delay:g} 秒后第 {attempt}/{max_attempts - 1} 次重试...",
                shift=True,
            )
            logger.event(
                "页面加载重试",
                页面=label,
                地址=url,
                错误=error_code,
                第几次=attempt,
                等待秒数=delay,
            )
            logger.debug(logger.summarize_exception(exc))
            await asyncio.sleep(delay)


def _cookies_signature(cookies):
    if not cookies:
        return None
    return frozenset(
        (
            cookie.get("name"),
            cookie.get("domain"),
            cookie.get("path"),
            cookie.get("value"),
        )
        for cookie in cookies
    )


def login_cookie_path(config: Config) -> str:
    return get_runtime_path("data", config.cookie_filename)


def remember_login_cookies(cookies, cookie_path=COOKIE_PATH) -> None:
    """记录已经落盘的凭证, 用于跳过重复写入。"""
    global _saved_cookies
    _saved_cookies = (cookie_path, _cookies_signature(cookies))


async def persist_login_cookies(context: BrowserContext, cookie_path=COOKIE_PATH) -> None:
    """凭证有变化时才写盘: 登录完成、Cookie 续期后立即保存, 中断也不丢。"""
    global _saved_cookies
    cookies = await context.cookies(ZHS_COOKIE_URLS)
    signature = _cookies_signature(cookies)
    if signature is None or (cookie_path, signature) == _saved_cookies:
        return
    try:
        save_cookies(cookies, cookie_path)
    except Exception as exc:
        logger.log_exception("保存登录 Cookies 失败.", exc)
        return
    _saved_cookies = (cookie_path, signature)
    logger.event("保存登录凭证", 条数=len(cookies), 文件=cookie_path)


def get_screen_size():
    if os.name == "nt":
        user32 = ctypes.windll.user32
        return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    return 1920, 1080


async def init_page(p: Playwright, config, cookies) -> tuple[Page, BrowserContext]:
    driver = "msedge" if config.driver == "edge" else config.driver
    logger.info(f"正在启动{config.driver}浏览器...")
    screen_width, screen_height = get_screen_size()
    logger.event(
        "启动浏览器",
        驱动=config.driver,
        通道=driver,
        可执行文件=config.exe_path or "默认",
        窗口大小=f"{screen_width}x{screen_height}",
    )
    launch_args = {
        "channel": driver,
        "headless": False,
        "executable_path": config.exe_path if config.exe_path else None,
        "args": [
            "--start-maximized",
            f"--window-size={screen_width},{screen_height}",
            "--window-position=0,0",
        ],
    }
    try:
        browser = await p.chromium.launch(**launch_args)
    except TargetClosedError as exc:
        logger.log_exception("首次启动浏览器失败,准备重试.", exc)
        logger.info("检测到浏览器首次启动失败,正在重试...")
        await asyncio.sleep(1)
        browser = await p.chromium.launch(**launch_args)
    logger.event("浏览器已启动", 版本=getattr(browser, "version", "未知"))
    # 使用真实窗口尺寸，避免 Playwright 默认 viewport 覆盖最大化窗口。
    context = await browser.new_context(viewport=None)
    if cookies:
        await context.add_cookies(cookies)
        logger.info("已加载 Cookies!")
    else:
        logger.info("未找到 Cookies,将跳转至登录页.")
    page = await context.new_page()
    logger.debug(f"{config.driver}浏览器启动完成.")
    # 抹去特征
    with open(get_runtime_path("resources", "stealth.min.js"), 'r') as f:
        js = f.read()
    await page.add_init_script(js)
    logger.debug("stealth.js执行完成.")
    page.set_default_timeout(24 * 3600 * 1000)

    return page, context


async def auto_login(context: BrowserContext, page: Page, config, modules=None) -> None:
    wait_start = time.time()
    await goto_with_retry(page, config.login_url, wait_until="commit", label="登录页")
    if not is_login_page(page.url):
        logger.info("检测到已登录,跳过登录步骤.")
        return

    if config.username and config.password:
        step = "选择学校" if config.school else "填写账号密码"
        try:
            if not config.school or await select_login_school(page, config.school):
                step = "填写账号密码"
                username_selector = LOGIN_STUDENT_ID_SELECTOR if config.school else LOGIN_USERNAME_SELECTOR
                username = await page.wait_for_selector(username_selector, state="visible", timeout=30000)
                password = await page.wait_for_selector(
                    f":is({LOGIN_PASSWORD_SELECTOR}):visible", state="visible", timeout=30000
                )
                await username.fill(config.username, timeout=30000)
                await password.fill(config.password, timeout=30000)
                await accept_login_terms(page)
                if await page.locator("#ableCaptchaEl").count():
                    step = "加载登录验证组件"
                    await page.wait_for_function("() => typeof window.AbleCaptcha === 'function'", timeout=30000)
                step = "点击登录按钮"
                await page.locator(f":is({LOGIN_SUBMIT_SELECTOR}):visible").first.click(timeout=30000)
                logger.event("自动登录", 方式="学号" if config.school else "账号密码", 状态="已点击登录")
                if not config.enableAutoCaptcha and is_login_page(page.url):
                    logger.info("已点击登录，如出现安全验证，请在浏览器中完成。")
            else:
                logger.warn("找到多个同名学校，请在浏览器中选择学校并完成登录。", shift=True)
        except TimeoutError:
            if is_login_page(page.url):
                logger.warn(f"{step}超时，请在浏览器中手动完成登录。", shift=True)
                logger.event("自动登录", 方式="手动", 原因=f"{step}超时")

    captcha_task = None
    if config.enableAutoCaptcha:
        if config.deepseek_api_key:
            logger.event("滑块任务", 状态="启动", 方式="DeepSeek")
            captcha_task = asyncio.create_task(
                solve_auto_captcha(page, config, wait=45.0)
            )
        elif modules:
            logger.event("滑块任务", 状态="启动", 方式="本地识别")
            captcha_task = asyncio.create_task(slider_verify(page, modules))

    try:
        await wait_for_login_complete(page)
    finally:
        if captcha_task:
            if not captcha_task.done():
                captcha_task.cancel()
            await asyncio.gather(captcha_task, return_exceptions=True)

    logger.event("登录完成", 耗时=f"{time.time() - wait_start:.1f}s", 地址=page.url)
    await persist_login_cookies(context, login_cookie_path(config))


async def ensure_login(
    context: BrowserContext, page: Page, cookies, config, modules=None
) -> bool:
    if cookies:
        cookie_path = login_cookie_path(config)
        logger.info("正在校验 Cookies 登录状态...")
        await goto_with_retry(
            page,
            config.login_url,
            wait_until="domcontentloaded",
            label="登录页",
        )
        try:
            await wait_for_login_complete(page, timeout=10000)
        except TimeoutError:
            pass
        if not is_login_page(page.url):
            logger.info("使用Cookies登录成功!")
            logger.event("登录状态", 结果="Cookies 有效", 地址=page.url)
            await persist_login_cookies(context, cookie_path)
            return True
        logger.warn("检测到 Cookies 已失效, 将重新登录.", shift=True)
        logger.event("登录状态", 结果="Cookies 失效", 地址=page.url)
        clear_cookies(cookie_path)
        remember_login_cookies(None, cookie_path)
        cookies = None

    if not config.username or not config.password:
        logger.info("请手动填写账号密码...")
    logger.info("正在等待登录完成...")
    await auto_login(context, page, config, modules)
    logger.info("登录成功!")
    return False


async def run_exam_mode(config) -> None:
    cookies = None
    if not config.attach_existing_chrome:
        cookie_path = login_cookie_path(config)
        cookies = load_cookies(cookie_path)
        remember_login_cookies(cookies, cookie_path)
    async with async_playwright() as playwright:
        session = await create_browser_session(playwright, config, cookies, logger)
        try:
            if not session.attached:
                await ensure_login(session.context, session.page, cookies, config)
            campus_url = "https://onlineweb.zhihuishu.com/onlinestuh5"
            try:
                await goto_with_retry(
                    session.page,
                    campus_url,
                    wait_until="commit",
                    timeout=30000,
                    label="在线学堂",
                    # 首次加载结束后立即监听用户手动打开的试卷。
                    max_attempts=1,
                )
            except PageNavigationError as exc:
                logger.warn(
                    f"在线学堂自动打开失败 ({exc.error_code})，请在当前标签页手动打开 {campus_url}",
                    shift=True,
                )
                logger.debug(logger.summarize_exception(exc.cause))
            logger.info(
                "请在在线学堂选择课程并进入作业考试。未提交的作业会逐份打开，当前窗口关闭后才会打开下一份。"
                "答完后自动暂存，请核对后自行交卷。",
                shift=True,
            )
            await watch_exam_pages(session.page, config.deepseek_api_key)
        finally:
            await session.close()


async def main(config) -> bool:
    modules, tasks = [], []
    event_loop_verify = asyncio.Event()
    event_loop_answer = asyncio.Event()
    playback_enabled = asyncio.Event()
    all_courses_complete = True
    run_ok = True
    if config.enableAutoCaptcha:
        logger.section("依赖安装")
        logger.info("正在检查依赖库...")
        modules = installer.start(config)
        logger.info("所有依赖库安装完成!")

    logger.section("登录")
    async with async_playwright() as p:
        cookie_path = login_cookie_path(config)
        cookies = load_cookies(cookie_path)
        remember_login_cookies(cookies, cookie_path)
        logger.event("本地凭证", 数量=len(cookies) if cookies else 0, 文件=cookie_path)
        page, context = await init_page(p, config, cookies)
        monitor_task = None
        try:
            login_by_cookie = await ensure_login(context, page, cookies, config, modules)

            logger.context(登录方式="Cookie" if login_by_cookie else "账号")
            tasks.extend(
                [
                    asyncio.create_task(
                        wait_for_verify(page, config, event_loop_verify)
                    ),
                    asyncio.create_task(video_optimize(page, config)),
                    asyncio.create_task(
                        skip_questions(page, event_loop_answer, config.deepseek_api_key)
                    ),
                    asyncio.create_task(play_video(page, playback_enabled)),
                ]
            )
            logger.event(
                "后台任务启动",
                任务=", ".join(task.get_coro().__name__ for task in tasks),
            )
            if config.enableHideWindow:
                await hide_window(page)
            monitor_task = asyncio.create_task(task_monitor(tasks))

            course_total = len(config.course_urls)
            for index, course_url in enumerate(config.course_urls, 1):
                logger.section(f"课程 {index}/{course_total}")
                logger.context(课程序号=f"{index}/{course_total}", 课程地址=course_url)
                logger.info("正在加载播放页...")
                await goto_with_retry(page, course_url, wait_until="commit", label="播放页")
                await page.wait_for_timeout(1500)
                if "login" in page.url:
                    logger.warn(
                        "播放页跳转到登录页, 当前登录状态已失效, 正在重新登录.",
                        shift=True,
                    )
                    logger.event("登录失效", 地址=page.url)
                    clear_cookies(cookie_path)
                    remember_login_cookies(None, cookie_path)
                    await ensure_login(context, page, None, config, modules)
                    logger.info("重新进入播放页...")
                    await goto_with_retry(page, course_url, wait_until="commit", label="播放页")
                    await page.wait_for_timeout(1500)

                current_url = (
                    page.url if page.url and page.url != "about:blank" else course_url
                )
                catalog = await detect_catalog_after_verification(page, current_url)
                logger.info(f"检测到 {catalog.name} 课程目录.")
                logger.context(目录类型=catalog.name)
                logger.event("课程目录", 类型=catalog.name, 地址=page.url)
                await persist_login_cookies(context, cookie_path)
                await optimize_page(page, config, catalog)
                logger.info("页面优化完成!")
                if catalog.course_title:
                    title_element = page.locator(catalog.course_title).first
                    if await title_element.count():
                        title = " ".join(
                            (await title_element.text_content() or "").split()
                        )
                        if title:
                            logger.info(f"当前课程:<<{title}>>")
                            logger.context(课程名称=title)
                            logger.event("当前课程", 名称=title)

                playback_enabled.clear()
                outcome = await run_course(
                    page, catalog, config, logger, playback_enabled
                )
                playback_enabled.clear()
                logger.event("课程结果", 结果=outcome.value, 目录类型=catalog.name)
                if outcome is CourseOutcome.FAILED:
                    logger.warn("课程未确认完成,已停止本轮运行.", shift=True)
                    run_ok = False
                    break
                if outcome is CourseOutcome.TIME_LIMIT:
                    all_courses_complete = False
        finally:
            for task in tasks:
                task.cancel()
            if monitor_task:
                monitor_task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if monitor_task:
                await asyncio.gather(monitor_task, return_exceptions=True)
            try:
                await persist_login_cookies(context, cookie_path)
            except Exception as exc:
                logger.log_exception("刷新登录 Cookies 失败.", exc)
            try:
                await context.browser.close()
            except TargetClosedError:
                pass

    logger.section("任务结束")
    logger.event(
        "运行结果",
        正常退出=run_ok,
        全部完成=all_courses_complete,
    )
    logger.clear_context()
    if not run_ok:
        logger.warn("本轮因课时进度未确认而停止.", shift=True)
        return False
    if all_courses_complete:
        logger.info("所有课程已学习完毕!")
    else:
        logger.info("本轮已按每门课程时限结束,仍有课程未完成.", shift=True)
    return True


def parse_args():
    parser = argparse.ArgumentParser(description="Autovisor")
    parser.add_argument("--config", default=None, help="配置文件路径(默认使用程序目录下的 config.ini)")
    parser.add_argument(
        "--check-browser",
        action="store_true",
        help="只检查 Chrome 启动和智慧树登录状态",
    )
    parser.add_argument(
        "--check-course",
        metavar="URL",
        help="阻止进度上报和自动播放,只检查课程目录选择器",
    )
    parser.add_argument("--answer-exam", action="store_true", help="开启智慧树作业考试答题模式")
    parser.add_argument(
        "--import-cookies",
        metavar="PATH",
        help="从 Requests CookieJar JSON 安全导入未过期的智慧树 Cookie",
    )
    return parser.parse_args()


def run_account(config: Config, args: argparse.Namespace) -> int:
    cookie_path = login_cookie_path(config)
    logger.context(配置文件=config.config_path, 账号配置=config.account_section)
    if config.account_section != "user-account":
        logger.info(f"本次使用账号配置 [{config.account_section}]")
    logger.event(
        "运行配置",
        驱动=config.driver,
        浏览器路径=config.exe_path or "默认",
        连接现有浏览器=config.attach_existing_chrome,
        账号="已填写" if config.username else "未填写",
        密码="已填写" if config.password else "未填写",
        自动滑块=config.enableAutoCaptcha,
        自动答题=bool(config.deepseek_api_key),
        隐藏窗口=config.enableHideWindow,
        静音=config.soundOff,
        倍速=config.limitSpeed,
        时限分钟=config.limitMaxTime,
        课程数=len(config.course_urls),
        镜像源=len(config.mirrors),
    )
    for index, course_url in enumerate(config.course_urls, 1):
        logger.event("课程地址", 序号=f"{index}/{len(config.course_urls)}", 地址=course_url)
    if args.import_cookies:
        from modules.utils import import_zhihuishu_cookies

        count = import_zhihuishu_cookies(args.import_cookies, cookie_path)
        logger.info(f"已安全导入 {count} 条智慧树 Cookie.", shift=True)
        return 0
    if args.check_browser:
        return asyncio.run(check_browser(config, logger, cookie_path))
    if args.check_course:
        return asyncio.run(
            check_course(args.check_course, config, logger, cookie_path)
        )
    if args.answer_exam:
        if not config.deepseek_api_key:
            logger.error("请在配置文件的 [deepseek] 中填写 api_key 后再启动作业考试模式。", shift=True)
            return 2
        asyncio.run(run_exam_mode(config))
        return 0
    if not config.course_urls:
        logger.error(f"[{config.course_section}] 未填写有效课程链接，跳过本账号。")
        return 2
    exam_urls = [url for url in config.course_urls if is_exam_url(url)]
    if exam_urls:
        remaining_urls = [url for url in config.course_urls if not is_exam_url(url)]
        hint = format_exam_url_hint(exam_urls[0])
        if not remaining_urls:
            logger.error(hint, shift=True)
            logger.event("配置错误", 原因="作业考试链接", 数量=len(exam_urls))
            return 2
        logger.warn(f"已忽略 {len(exam_urls)} 个作业/考试链接: {hint}", shift=True)
        logger.event("配置跳过", 原因="作业考试链接", 数量=len(exam_urls))
        config.course_urls = remaining_urls
    return 0 if asyncio.run(main(config)) else 1


def cli() -> int:
    global logger
    args = parse_args()
    print_banner()
    logger = Logger()
    exit_code = 0
    try:
        logger.section("初始化")
        logger.info("程序启动中...")
        logger.event(
            "运行环境",
            版本=__version__,
            Python=platform.python_version(),
            运行方式="打包" if getattr(sys, "frozen", False) else "源码",
            系统=platform.system(),
            系统版本=platform.release(),
            系统架构=platform.machine(),
            启动参数=(f"[{' '.join(sys.argv[1:])}]" if sys.argv[1:] else "无"),
            日志文件=logger.filename,
        )
        updater.check_for_update(logger)
        installer.validate_python_version()
        base_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
        config_path = args.config or os.path.join(base_dir, "config.ini")
        mirrors_path = os.path.join(base_dir, "data", "mirrors.json")
        accounts = Config(config_path, mirrors_path).enabled_accounts()
        if args.import_cookies and len(accounts) != 1:
            raise ConfigError("导入 Cookie 时只能启用一个账号，请将其他账号设为 active = 0。")
        for account in accounts:
            result = run_account(account, args)
            if result:
                exit_code = result
    except TargetClosedError as exc:
        if "BrowserType.launch" in repr(exc):
            logger.log_exception("浏览器相关流程异常结束.", exc)
            logger.error("浏览器启动失败,请检查 Chrome 或 CDP 配置!")
        else:
            logger.debug(f"浏览器关闭结束运行: {logger.summarize_exception(exc)}")
        exit_code = 1
    except ConfigError as exc:
        logger.error(f"配置文件无效: {exc}", shift=True)
        exit_code = 1
    except PageNavigationError as exc:
        logger.log_exception("页面加载失败，已达到最大重试次数.", exc.cause, shift=True)
        logger.error(format_navigation_error_hint(exc))
        exit_code = 1
    except CatalogLoadError as exc:
        logger.log_exception("课程目录加载失败.", exc, shift=True)
        logger.error(exc.hint)
        exit_code = 1
    except Exception as exc:
        logger.log_exception("程序运行时出现未处理异常.", exc, shift=True)
        if isinstance(exc, KeyError):
            logger.error(f"配置文件错误!")
        elif isinstance(exc, FileNotFoundError):
            logger.error(f"依赖文件缺失: {exc.filename},请重新安装程序!")
        elif isinstance(exc, UnicodeDecodeError):
            logger.error("配置文件编码错误,保存时请选择UTF-8或GBK编码!")
        else:
            logger.error("系统出错,请检查后重新启动!")
        exit_code = 1
    finally:
        logger.save()
        if getattr(sys, "frozen", False) and sys.stdin.isatty():
            try:
                input("程序已结束,按Enter退出...")
            except EOFError:
                # 非交互式运行(重定向/自动化)时 stdin 可能已关闭, 不应视作异常
                pass
    return exit_code


if __name__ == "__main__":
    sys.exit(cli())
