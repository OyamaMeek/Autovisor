import time
from enum import Enum
from urllib.parse import urlparse

from playwright.async_api import Page, TimeoutError

from modules.course_playback import elapsed_minutes, learn_lesson, review_lesson
from modules.lesson_navigation import (
    CatalogSelectors,
    detect_catalog,
    lesson_progress,
    wait_for_lesson_active,
)
from modules.tasks import has_visible_verification, wait_until_verification_hidden
from modules.utils import dismiss_legacy_dialogs, get_filtered_class, get_lesson_name
from modules.fusion_adapter import FusionAdapter

# 课时项(<li>)的点击发生在 set_default_timeout(10000) 之前, 不显式限时就会沿用
# 页面默认的 24 小时; 弹窗未关、被遮挡等异常情况下会一直卡在可操作性等待上。
LESSON_CLICK_TIMEOUT_MS = 10_000

# 目录节点在 detect_catalog 里刚确认过存在, 这里只做一次快速复核。
CATALOG_ATTACH_TIMEOUT_MS = 5_000

# 播放页 SPA 渲染、跳转或校园网慢速加载时，给课程目录识别留足等待时间。
CATALOG_LOAD_TIMEOUT_SECONDS = 60


class CourseOutcome(Enum):
    COMPLETED = "completed"
    TIME_LIMIT = "time_limit"
    FAILED = "failed"


class CatalogLoadError(RuntimeError):
    """课程目录无法加载时抛出，附带面向终端的明确排查提示。"""

    def __init__(
        self,
        message: str,
        *,
        url: str = "",
        reason: str = "timeout",
        hint: str = "",
    ):
        self.url = url
        self.reason = reason
        self.hint = hint or message
        super().__init__(message)


def is_exam_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if host == "onlineexamh5new.zhihuishu.com" or (
        host.endswith(".zhihuishu.com") and host.startswith("onlineexam")
    ):
        return True
    path_and_fragment = f"{parsed.path}#{parsed.fragment}".lower()
    return "/stuexamweb" in path_and_fragment or "/webexamlist" in path_and_fragment


def format_exam_url_hint(url: str = "") -> str:
    detail = f"（{url}）" if url else ""
    return (
        f"检测到作业/考试页面链接{detail}，该页面不是课程视频播放页，无法在刷课模式下运行。"
        "如需自动完成作业或考试，请使用 --answer-exam 启动作业考试模式"
        "（macOS: ./run_macos.sh --answer-exam；Windows: ./Autovisor.exe --answer-exam）；"
        "请在对应账号的 [course-url:编号]（旧配置为 [course-url]）中填写课程视频播放页地址。"
    )


def _format_catalog_timeout_hint(url: str, timeout_seconds: float) -> str:
    current = (url or "").strip()
    if is_exam_url(current):
        return format_exam_url_hint(current)
    if "login" in current.lower():
        return (
            f"课程目录加载超时（已等待 {timeout_seconds:g} 秒），页面似乎跳转回了登录页，"
            "当前登录状态可能已失效。请重新运行并完成登录后重试！"
        )
    return (
        f"课程目录加载超时（已等待 {timeout_seconds:g} 秒），未能识别到课程视频目录。"
        "请确认对应账号的 [course-url:编号]（旧配置为 [course-url]）中填写了课程视频播放页地址，"
        "并检查浏览器中课程页是否已正常加载或存在待处理弹窗/安全验证！"
    )


async def detect_catalog_after_verification(
    page: Page,
    course_url: str,
    timeout_seconds: float = CATALOG_LOAD_TIMEOUT_SECONDS,
) -> CatalogSelectors:
    def _current_url() -> str:
        page_url = getattr(page, "url", "")
        if isinstance(page_url, str) and page_url and page_url != "about:blank":
            return page_url
        return course_url

    for candidate_url in (course_url, _current_url()):
        if is_exam_url(candidate_url):
            raise CatalogLoadError(
                "当前链接为作业/考试页面，无法在刷课模式下加载课程目录",
                url=candidate_url,
                reason="exam_url",
                hint=format_exam_url_hint(candidate_url),
            )

    deadline = time.monotonic() + timeout_seconds
    while True:
        current_url = _current_url()
        if is_exam_url(current_url):
            raise CatalogLoadError(
                "当前页面已跳转到作业/考试页面，无法在刷课模式下加载课程目录",
                url=current_url,
                reason="exam_url",
                hint=format_exam_url_hint(current_url),
            )
        if await has_visible_verification(page):
            await wait_until_verification_hidden(page)
            deadline = time.monotonic() + timeout_seconds
        remaining_ms = int(max(0, deadline - time.monotonic()) * 1000)
        if remaining_ms <= 0:
            raise CatalogLoadError(
                f"课程目录加载超时（已等待 {timeout_seconds:g} 秒），且未检测到可处理的安全验证",
                url=current_url,
                reason="timeout",
                hint=_format_catalog_timeout_hint(current_url, timeout_seconds),
            )
        try:
            return await detect_catalog(
                page, current_url, timeout_ms=min(1000, remaining_ms)
            )
        except RuntimeError:
            continue


async def _click_lesson(
    page: Page,
    lesson,
    catalog: CatalogSelectors,
    position: str,
    logger,
) -> bool:
    if catalog.name == "legacy":
        await dismiss_legacy_dialogs(page)
    elif catalog.name == "fusion":
        await FusionAdapter.close_finished_exercise(page)
    try:
        await lesson.click(timeout=LESSON_CLICK_TIMEOUT_MS)
        return True
    except TimeoutError as exc:
        recovered = False
        if await has_visible_verification(page):
            await wait_until_verification_hidden(page)
            recovered = True
        if catalog.name == "legacy" and await dismiss_legacy_dialogs(page):
            recovered = True
        if catalog.name == "fusion" and await FusionAdapter.close_finished_exercise(page):
            recovered = True
        if recovered:
            try:
                await lesson.click(timeout=LESSON_CLICK_TIMEOUT_MS)
                return True
            except TimeoutError as retry_exc:
                exc = retry_exc
        logger.log_exception(
            f"点击课时超时(序号: {position}, 目录类型: {catalog.name}).",
            exc,
            shift=True,
        )
        logger.error(f"无法点击课时,页面可能存在未关闭弹窗(目录类型: {catalog.name}).")
        logger.event("课程结果", 结果="课时点击超时", 序号=position)
        return False


async def run_course(
    page: Page,
    catalog: CatalogSelectors,
    config,
    logger,
    playback_enabled,
) -> CourseOutcome:
    await page.wait_for_selector(
        catalog.item, state="attached", timeout=CATALOG_ATTACH_TIMEOUT_MS
    )
    # 融合共享课: 默认折叠的目录需先展开, 否则 get_filtered_class 采不全课时。
    if catalog.name == "fusion":
        await FusionAdapter.expand_catalog(page)
        await page.wait_for_timeout(400)
    to_learn = await get_filtered_class(page, catalog)
    learning = bool(to_learn)
    lessons = (
        to_learn
        if learning
        else await get_filtered_class(page, catalog, include_all=True)
    )
    logger.event(
        "目录筛选",
        模式="学习" if learning else "复习",
        待学课时=len(to_learn),
        本轮课时=len(lessons),
    )
    if not lessons:
        logger.error("课程目录中没有可播放的视频课时.")
        logger.event("课程结果", 结果="无可用课时")
        return CourseOutcome.FAILED

    start_time = time.time()
    paused_time = 0.0
    for index, lesson in enumerate(lessons):
        position = f"{index + 1}/{len(lessons)}"
        playback_enabled.clear()
        if not await _click_lesson(page, lesson, catalog, position, logger):
            return CourseOutcome.FAILED
        active = await wait_for_lesson_active(lesson, catalog)
        if not active:
            logger.warn("课时切换超时,正在重试一次.", shift=True)
            logger.event(
                "课时激活超时",
                序号=position,
                目录类型=catalog.name,
                选择器=catalog.active,
            )
            if not await _click_lesson(page, lesson, catalog, position, logger):
                return CourseOutcome.FAILED
            active = await wait_for_lesson_active(lesson, catalog)
        if not active:
            logger.error(f"无法选中课时,目录类型: {catalog.name}")
            logger.event("课程结果", 结果="课时无法选中", 序号=position)
            return CourseOutcome.FAILED

        await page.wait_for_timeout(1000)
        title = await get_lesson_name(page, lesson, catalog)
        logger.info(f"正在学习:{title}")
        initial_progress = await lesson_progress(lesson, catalog)
        logger.context(课时序号=position, 课时名称=title)
        logger.event(
            "课时开始",
            序号=position,
            标题=title,
            平台进度=f"{initial_progress}%",
        )
        lesson_start = time.time()
        page.set_default_timeout(10000)
        await page.wait_for_selector("video", state="attached")
        playback_enabled.set()

        if learning:
            added_pause, completed, reached_limit = await learn_lesson(
                page, start_time, paused_time, lesson, catalog, config, logger
            )
        else:
            added_pause, completed, reached_limit = await review_lesson(
                page, start_time, paused_time, config, logger
            )
        paused_time += added_pause

        final_progress = await lesson_progress(lesson, catalog)
        logger.event(
            "课时结果",
            序号=position,
            标题=title,
            完成=completed,
            达到时限=reached_limit,
            平台进度=f"{final_progress}%",
            本课用时=f"{time.time() - lesson_start:.0f}s",
        )
        if reached_limit:
            logger.info(f"当前课程已达时限:{config.limitMaxTime}min", shift=True)
            logger.info("即将进入下门课程!")
            logger.event("课程结果", 结果="达到时限", 课时数=len(lessons))
            return CourseOutcome.TIME_LIMIT
        if not completed:
            logger.warn(
                f'"{title}" 未能确认播放完成,本轮停止切换下一课.',
                shift=True,
            )
            logger.event(
                "课程结果",
                结果="课时未确认完成",
                序号=position,
                平台进度=f"{final_progress}%",
            )
            return CourseOutcome.FAILED

        if index < len(lessons) - 1:
            logger.info(f'"{title}" 已完成!', shift=True)
            logger.info(
                f"本次课程已学习:{elapsed_minutes(start_time, paused_time):.1f} min"
            )

    if learning:
        logger.info("已学完本课程全部内容!", shift=True)
        print("==" * 10)
    else:
        logger.info(f'"{title}" 已完成!', shift=True)
    logger.event("课程结果", 结果="全部完成", 课时数=len(lessons))
    return CourseOutcome.COMPLETED
