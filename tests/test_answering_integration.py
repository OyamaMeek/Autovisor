import asyncio
import contextlib
import io
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from playwright.async_api import async_playwright

from Autovisor import run_exam_mode
from modules.answering import AnswerError, answer_question, ask_deepseek
from modules.browser import BrowserSession
from modules.exam_answering import fill_exam, watch_exam_pages
from modules.fusion_adapter import FusionAdapter
from modules.logger import Logger
from modules.tasks import skip_questions


class _DeepSeekHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.request = (self.path, self.headers["Authorization"], request)
        self.server.request_received.set()
        self.server.reply_ready.wait(timeout=10)
        reply = self.server.reply(request) if callable(self.server.reply) else self.server.reply
        body = json.dumps(reply).encode("utf-8")
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class _DeepSeekHTTPTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        local_dir = Path(__file__).resolve().parents[1] / ".autovisor"
        local_dir.mkdir(mode=0o700, exist_ok=True)
        runtime_dir = TemporaryDirectory(dir=local_dir)
        self.addCleanup(runtime_dir.cleanup)
        runtime_patch = patch.object(Logger(), "runtime_root", runtime_dir.name)
        runtime_patch.start()
        self.addCleanup(runtime_patch.stop)
        self.history_path = Path(runtime_dir.name) / ".autovisor" / "deepseek-answers.md"

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _DeepSeekHandler)
        self.server.status = 200
        self.server.request_received = threading.Event()
        self.server.reply_ready = threading.Event()
        self.server.reply_ready.set()
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.reply_ready.set)
        endpoint = f"http://127.0.0.1:{self.server.server_port}/chat/completions"
        endpoint_patch = patch("modules.answering.DEEPSEEK_API_URL", endpoint)
        endpoint_patch.start()
        self.addCleanup(endpoint_patch.stop)

    def set_answers(self, answers):
        self.server.reply = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"answers": answers}),
        }}]}


class DeepSeekHistoryTests(_DeepSeekHTTPTestCase):
    async def test_valid_answers_append_to_markdown(self):
        self.set_answers([2])
        self.assertEqual(await ask_deepseek("单选题：一加一等于多少？", ["一", "二"], "key-for-test"), [1])
        first_record = self.history_path.read_text(encoding="utf-8")
        self.assertIn("单选题：一加一等于多少？", first_record)
        self.assertIn("选项\n    1. 一\n    2. 二", first_record)
        self.assertIn("答案\n    2. 二", first_record)

        self.set_answers([1, 3])
        self.assertEqual(await ask_deepseek("多选题：选择质数。", ["二", "四", "五"], "key-for-test"), [0, 2])
        records = self.history_path.read_text(encoding="utf-8")
        self.assertTrue(records.startswith(first_record))
        self.assertEqual(records.count("\n    答案\n"), 2)
        self.assertIn("多选题：选择质数。", records)
        self.assertIn("答案\n    1. 二\n    3. 五", records)
        self.assertNotIn("key-for-test", records)

        self.set_answers([])
        with self.assertRaises(AnswerError):
            await ask_deepseek("无有效答案的题目", ["二", "四"], "key-for-test")
        self.assertEqual(self.history_path.read_text(encoding="utf-8"), records)

    async def test_write_failure_warns_and_returns_valid_answer(self):
        self.history_path.mkdir(parents=True)
        self.set_answers([1])
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            self.assertEqual(await ask_deepseek("单选题", ["二", "四"], "key-for-test"), [0])
        self.assertIn("无法保存 DeepSeek 答案", output.getvalue())


@unittest.skipUnless(os.environ.get("AUTOVISOR_TEST_BROWSER") == "1", "需要显式启用真实浏览器测试")
class BrowserAnswerTests(_DeepSeekHTTPTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await self.playwright.chromium.launch(channel="chrome", headless=True)
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page()

    async def _check_fusion_manual_answer(self, api_key):
        await self.page.set_content('''
            <div class="ai-class-exercise-dialog">
                <p>单选题：1 + 1 等于多少？</p>
                <button class="option" onclick="this.dataset.clicked='yes'">2</button>
                <button class="option" onclick="this.dataset.clicked='yes'">3</button>
                <div class="el-dialog__footer"><button class="el-button"
                    onclick="document.body.dataset.submitted = 'yes'">提交</button></div>
            </div>
        ''')
        await self._assert_fusion_waits_for_user(api_key)

    async def _assert_fusion_waits_for_user(self, api_key):
        task = asyncio.create_task(FusionAdapter.skip_ai_exercise(self.page, api_key))
        try:
            await asyncio.sleep(0.5)
            self.assertFalse(task.done())
            self.assertEqual(await self.page.locator("[data-clicked]").count(), 0)
            self.assertTrue(await self.page.locator(".ai-class-exercise-dialog").is_visible())
            self.assertIsNone(await self.page.locator("body").get_attribute("data-submitted"))
            await self.page.locator(".ai-class-exercise-dialog").evaluate("el => el.remove()")
            self.assertTrue(await asyncio.wait_for(task, timeout=3))
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_missing_key_keeps_fusion_question_open_without_request(self):
        await self._check_fusion_manual_answer("")
        self.assertFalse(self.server.request_received.is_set())

    async def test_failed_authentication_keeps_fusion_question_open(self):
        self.server.status = 401
        self.server.reply = {"error": {"message": "Invalid API key"}}
        await self._check_fusion_manual_answer("key-for-test")
        self.assertTrue(self.server.request_received.is_set())

    async def test_unfinished_response_keeps_fusion_question_open(self):
        self.set_answers([1])
        self.server.reply["choices"][0]["finish_reason"] = "length"
        await self._check_fusion_manual_answer("key-for-test")
        self.assertTrue(self.server.request_received.is_set())

    async def test_legacy_monitor_does_not_close_fusion_dialog(self):
        await self.page.set_content('''
            <div class="el-dialog ai-class-exercise-dialog" tabindex="0"
                 onkeydown="this.remove()">
                <button class="option">选项</button>
            </div>
        ''')
        task = asyncio.create_task(skip_questions(self.page, asyncio.Event(), ""))
        try:
            await asyncio.sleep(2.5)
            self.assertTrue(await self.page.locator(".ai-class-exercise-dialog").is_visible())
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_legacy_question_uses_deepseek_answer_and_closes_dialog(self):
        self.set_answers([2])
        await self.page.set_content('''
            <div class="el-dialog" tabindex="0" onkeydown="if(event.key==='Escape') this.hidden=true">
                <div class="el-scrollbar__view"><button class="number">1</button></div>
                <p>单选题：1 + 1 等于多少？</p>
                <button class="topic-item" onclick="document.body.dataset.answer='1'">3</button>
                <button class="topic-item" onclick="document.body.dataset.answer='2'">2</button>
                <button class="topic-item" onclick="document.body.dataset.answer='3'">5</button>
            </div>
        ''')
        completed = asyncio.Event()
        task = asyncio.create_task(skip_questions(self.page, completed, "key-for-test"))
        try:
            await asyncio.wait_for(completed.wait(), timeout=10)
            self.assertEqual(await self.page.locator("body").get_attribute("data-answer"), "2")
            self.assertFalse(await self.page.locator(".el-dialog").is_visible())
            path, authorization, request = self.server.request
            self.assertEqual(path, "/chat/completions")
            self.assertEqual(authorization, "Bearer key-for-test")
            self.assertEqual(request["model"], "deepseek-flash")
            self.assertEqual(request["response_format"], {"type": "json_object"})
            question = json.loads(request["messages"][1]["content"])
            self.assertIn("1 + 1", question["question"])
            self.assertEqual(question["options"], ["3", "2", "5"])
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _open_fusion_judgment(self):
        await self.page.set_content('''
            <div class="ai-class-exercise-dialog">
                <div class="ai-class-exercise-dialog-header">AI随堂练习
                    <img class="header-icon" width="30" height="30" alt="关闭">
                </div>
                <div class="el-dialog__body"><div class="ques-list"><div class="item">
                    <div class="row"><span class="type">1. [判断题]</span>
                        <div class="question-info">外来物种入侵会威胁自然生态系统的生物多样性（ ）</div>
                    </div>
                    <div class="option" onclick="this.dataset.clicked='A'">
                        <span class="class-question-select">A</span><span class="answer">正确</span>
                    </div>
                    <div class="option" onclick="this.dataset.clicked='B'">
                        <span class="class-question-select">B</span><span class="answer">错误</span>
                    </div>
                </div></div></div>
                <div class="el-dialog__footer"><button class="el-button"
                    onclick="this.closest('.ai-class-exercise-dialog').hidden=true">提交作答</button></div>
            </div>
        ''')

    async def _open_fusion_result(self, *, after_submit=False):
        await self._open_fusion_judgment()
        self.set_answers([1])
        await self.page.locator(".ai-class-exercise-dialog").evaluate("""(dialog, afterSubmit) => {
            const footer = dialog.querySelector(".el-button");
            const showResult = () => {
                footer.classList.add("is-finish");
                footer.onclick = () => { footer.dataset.clicked = "yes"; };
                dialog.querySelector(".item").insertAdjacentHTML("beforeend",
                    '<span class="correct-ops">正确答案 A</span>');
            };
            if (afterSubmit) footer.onclick = showResult;
            else showResult();
            dialog.querySelector(".header-icon").onclick = () => { dialog.hidden = true; };
        }""", after_submit)

    async def test_fusion_partial_result_waits_for_user(self):
        await self._open_fusion_result()
        await self.page.locator(".item").evaluate("""item => {
            const second = item.cloneNode(true);
            second.querySelector(".correct-ops").remove();
            item.after(second);
        }""")
        await self._assert_fusion_waits_for_user("key-for-test")
        self.assertFalse(self.server.request_received.is_set())

    async def test_fusion_reopened_result_does_not_request_another_answer(self):
        await self._open_fusion_result()
        handled = await asyncio.wait_for(FusionAdapter.skip_ai_exercise(self.page, "key-for-test"), 4)
        self.assertFalse(self.server.request_received.is_set())
        self.assertEqual(await self.page.locator("[data-clicked]").count(), 0)
        self.assertFalse(await self.page.locator(".ai-class-exercise-dialog").is_visible())
        self.assertTrue(handled)

    async def test_fusion_result_after_submit_is_closed(self):
        await self._open_fusion_result(after_submit=True)
        self.assertTrue(await asyncio.wait_for(FusionAdapter.skip_ai_exercise(self.page, "key-for-test"), 8))
        self.assertEqual(await self.page.locator("[data-clicked]").get_attribute("data-clicked"), "A")
        self.assertFalse(await self.page.locator(".ai-class-exercise-dialog").is_visible())

    async def test_fusion_unconfirmed_submission_waits_for_user(self):
        await self._open_fusion_judgment()
        self.set_answers([1])
        await self.page.locator(".el-button").evaluate("""button => {
            button.onclick = () => { button.dataset.submitted = "yes"; };
        }""")
        task = asyncio.create_task(FusionAdapter.skip_ai_exercise(self.page, "key-for-test"))
        try:
            await self.page.locator("[data-submitted]").wait_for(timeout=4000)
            await asyncio.sleep(5.5)
            self.assertFalse(task.done())
            self.assertTrue(await self.page.locator(".ai-class-exercise-dialog").is_visible())
            await self.page.locator(".ai-class-exercise-dialog").evaluate("el => el.remove()")
            self.assertTrue(await asyncio.wait_for(task, 3))
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_fusion_header_icon_does_not_block_text_judgment(self):
        await self._open_fusion_judgment()
        self.set_answers([1])
        self.assertTrue(await self.page.locator(".header-icon").is_visible())
        self.assertTrue(await asyncio.wait_for(FusionAdapter.skip_ai_exercise(self.page, "key-for-test"), 4))
        payload = json.loads(self.server.request[2]["messages"][1]["content"])
        self.assertEqual(payload["question"].splitlines(), [
            "1. [判断题]", "外来物种入侵会威胁自然生态系统的生物多样性（ ）",
        ])
        self.assertEqual(payload["options"], ["正确", "错误"])
        self.assertEqual(await self.page.locator("[data-clicked]").get_attribute("data-clicked"), "A")
        self.assertFalse(await self.page.locator(".ai-class-exercise-dialog").is_visible())

    async def test_fusion_question_and_option_media_require_manual_answer(self):
        for selector, tag in ((".question-info", "img"), (".answer", "canvas")):
            with self.subTest(selector=selector):
                await self._open_fusion_judgment()
                await self.page.locator(selector).first.evaluate("""(el, tag) => {
                    const media = document.createElement(tag);
                    media.width = media.height = 30;
                    el.append(media);
                }""", tag)
                await self._assert_fusion_waits_for_user("key-for-test")
                self.assertFalse(self.server.request_received.is_set())

    async def test_fusion_waits_for_question_after_header_appears(self):
        await self._open_fusion_judgment()
        self.set_answers([2])
        await self.page.locator(".ques-list").evaluate("""list => {
            list.hidden = true;
            setTimeout(() => { list.hidden = false; }, 300);
        }""")
        self.assertTrue(await asyncio.wait_for(FusionAdapter.skip_ai_exercise(self.page, "key-for-test"), 4))
        self.assertEqual(await self.page.locator("[data-clicked]").get_attribute("data-clicked"), "B")

    async def test_fusion_multiple_answers_are_selected_before_submit(self):
        self.set_answers([2, 4])
        await self.page.set_content('''
            <div class="ai-class-exercise-dialog">
                <p>多选题：选择所有质数。</p>
                <label class="option"><input type="checkbox" value="1">4</label>
                <label class="option"><input type="checkbox" value="2">2</label>
                <label class="option"><input type="checkbox" value="3">9</label>
                <label class="option"><input type="checkbox" value="4">3</label>
                <div class="el-dialog__footer"><button class="el-button"
                    onclick="this.closest('.ai-class-exercise-dialog').hidden=true">提交</button></div>
            </div>
        ''')
        self.assertTrue(await asyncio.wait_for(FusionAdapter.skip_ai_exercise(self.page, "key-for-test"), timeout=10))
        self.assertEqual(
            await self.page.locator("input:checked").evaluate_all("els => els.map(el => el.value)"),
            ["2", "4"],
        )
        self.assertFalse(await self.page.locator(".ai-class-exercise-dialog").is_visible())

    async def test_changed_question_does_not_receive_stale_answer(self):
        await self._check_changed_question("el => el.textContent = '新的题目'")

    async def test_late_question_image_does_not_receive_text_answer(self):
        await self._check_changed_question("el => el.append(document.createElement('canvas'))")

    async def _check_changed_question(self, change):
        self.set_answers([1])
        self.server.reply_ready.clear()
        await self.page.set_content('''
            <div id="question"><p>单选题：1 + 1 等于多少？</p>
                <button class="option" onclick="this.dataset.clicked='yes'">2</button>
                <button class="option" onclick="this.dataset.clicked='yes'">3</button>
            </div>
        ''')
        task = asyncio.create_task(answer_question(self.page.locator("#question"), ".option", "key-for-test"))
        try:
            self.assertTrue(await asyncio.to_thread(self.server.request_received.wait, 5))
            await self.page.locator("p").evaluate(change)
            self.server.reply_ready.set()
            with self.assertRaisesRegex(AnswerError, "题目已变化"):
                await asyncio.wait_for(task, timeout=5)
            self.assertEqual(await self.page.locator("[data-clicked]").count(), 0)
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def _serve_exam(self, route="dohomework", query=""):
        base_url = "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html"
        exam = Path(__file__).with_name("fixtures") / "exam_paper.html"
        await self.page.context.route(base_url + "*", lambda request_route: request_route.fulfill(path=exam))
        params = "recruit/work/exam/course/school" + ("/0" if route == "dohomework" else "")
        return f"{base_url}{query}#/webExamList/{route}/{params}"

    def _start_exam_mode(self):
        session = BrowserSession(self.browser, self.page.context, self.page, attached=True)
        config = SimpleNamespace(attach_existing_chrome=True, deepseek_api_key="key-for-test")

        async def run():
            with patch("Autovisor.create_browser_session", return_value=session), patch(
                "Autovisor.logger", Logger(), create=True
            ):
                await run_exam_mode(config)

        return asyncio.create_task(run())

    async def test_unsubmitted_homework_opens_once_in_order_after_list_refresh(self):
        self.set_answers([2])
        first = await self._serve_exam(query="?kind=single&keepOpen")
        second = first.replace("/work/", "/work-two/").replace("&keepOpen", "")
        first_loads = []

        async def serve_first_homework(route):
            first_loads.append(route.request.url)
            if len(first_loads) == 1:
                await route.fulfill(content_type="text/html", body="<main>Loading</main>")
            else:
                await route.fallback()

        await self.page.context.route(first.split("#", 1)[0], serve_first_homework)
        list_url = "https://onlineexamh5new.zhihuishu.com/stuExamWeb.html#/webExamList?recruitId=recruit"
        await self.page.route("**/stuExamWeb.html", lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'''
                <li id="examStateTabWsj">未提交</li>
                <ul id="work">
                    <li><div class="examItemWrap">
                        <span class="percentage_number">作业</span>
                        <div class="examTit"><span class="name">单元测试</span></div>
                        <ul class="examInfoList"><li>对应章节 第二章</li></ul>
                        <a title="开始答题"><span class="themeBg" onclick="openWork(1)">开始答题</span></a>
                    </div></li>
                    <li><div class="examItemWrap">
                        <span class="percentage_number">作业</span>
                        <div class="examTit"><span class="name">单元测试</span></div>
                        <ul class="examInfoList"><li>对应章节 第三章</li></ul>
                        <a title="开始答题"><span class="themeBg" onclick="openWork(2)">开始答题</span></a>
                    </div></li>
                    <li><div class="examItemWrap">
                        <span class="percentage_number">考试</span>
                        <a title="开始答题"><span class="themeBg" onclick="opened.push('exam')">开始答题</span></a>
                    </div></li>
                </ul>
                <script>
                    const urls = {json.dumps([first, second])};
                    const opened = [];
                    const stashed = [];
                    addEventListener('message', event => {{
                        if (event.origin === location.origin && event.data.stashed) {{
                            stashed.push(event.data);
                            work.innerHTML = work.innerHTML;
                        }}
                    }});
                    function openWork(index) {{
                        opened.push([index, stashed.length]);
                        const paper = window.open();
                        setTimeout(() => {{ paper.location.href = urls[index - 1]; }}, index === 1 ? 1800 : 200);
                    }}
                </script>
            ''',
        ))
        await self.page.goto(list_url)
        load_timeout = patch("modules.exam_answering.PAPER_LOAD_TIMEOUT_MS", 1000)
        load_timeout.start()
        self.addCleanup(load_timeout.stop)
        task = asyncio.create_task(watch_exam_pages(self.page, "key-for-test"))
        try:
            await asyncio.sleep(0.6)
            self.assertEqual(await self.page.evaluate("opened"), [])
            async with self.page.expect_popup(timeout=5000) as popup:
                await self.page.locator("#examStateTabWsj").evaluate("tab => tab.classList.add('cur')")
            paper = await popup.value
            await asyncio.sleep(1.6)
            self.assertEqual(await self.page.evaluate("opened"), [[1, 0]])
            await self.page.wait_for_function("stashed.length === 1", timeout=7000)
            await asyncio.sleep(1)
            self.assertEqual(await self.page.evaluate("opened"), [[1, 0]])
            await paper.close()
            await self.page.wait_for_function("stashed.length === 2", timeout=7000)
            self.assertEqual(await self.page.evaluate("stashed"), [
                {"paper": "#/webExamList/dohomework/recruit/work/exam/course/school/0", "stashed": "2", "submitted": None},
                {"paper": "#/webExamList/dohomework/recruit/work-two/exam/course/school/0", "stashed": "2", "submitted": None},
            ])
            await asyncio.sleep(0.6)
            self.assertEqual(await self.page.evaluate("opened"), [[1, 0], [2, 1]])
            self.assertEqual(len(first_loads), 2)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_exam_refreshes_only_once_when_questions_stay_blank(self):
        self.set_answers([2])
        url = await self._serve_exam("doexamination", "?kind=single")
        loads = []

        async def serve_blank_exam(route):
            loads.append(route.request.url)
            if len(loads) <= 2:
                await route.fulfill(content_type="text/html", body="<main>Loading</main>")
            else:
                await route.fallback()

        await self.page.route(url.split("#", 1)[0], serve_blank_exam)
        await self.page.goto(url)
        with patch("modules.exam_answering.PAPER_LOAD_TIMEOUT_MS", 500):
            task = asyncio.create_task(watch_exam_pages(self.page, "key-for-test"))
            try:
                async with self.page.expect_event("domcontentloaded", timeout=2000):
                    pass
                await asyncio.sleep(1.6)
                self.assertEqual(len(loads), 2)
                self.assertEqual(self.page.url, url)
                self.assertFalse(self.server.request_received.is_set())
                await self.page.reload()
                await self.page.get_by_text("保存成功！", exact=True).wait_for(timeout=5000)
                self.assertEqual(await self.page.locator("body").get_attribute("data-saved0"), "2")
                self.assertEqual(len(loads), 3)
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def test_exam_keeps_platform_verification_open_while_waiting_for_questions(self):
        url = await self._serve_exam("doexamination")
        await self.page.goto(url)
        await self.page.set_content('<main>Loading</main>')
        with patch("modules.exam_answering.PAPER_LOAD_TIMEOUT_MS", 500):
            task = asyncio.create_task(watch_exam_pages(self.page, "key-for-test"))
            try:
                await asyncio.sleep(0.2)
                await self.page.locator("main").evaluate(
                    "el => { el.className = 'yidun_modal__title'; el.textContent = '请完成验证'; }"
                )
                await asyncio.sleep(1)
                self.assertTrue(await self.page.get_by_text("请完成验证").is_visible())
                self.assertFalse(self.server.request_received.is_set())
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def test_exam_keeps_checked_answer_when_save_fails(self):
        self.set_answers([2])
        url = await self._serve_exam("doexamination", "?kind=single")
        await self.page.goto(url)
        await self.page.get_by_role("button", name="保存").evaluate("button => button.remove()")
        task = asyncio.create_task(watch_exam_pages(self.page, "key-for-test"))
        try:
            await self.page.locator("input:checked").wait_for(state="attached", timeout=5000)
            await asyncio.sleep(3.1)
            self.assertEqual(await self.page.locator("input:checked").input_value(), "2")
            self.assertEqual(await self.page.get_by_role("button", name="保存").count(), 0)
            self.assertIsNone(await self.page.locator("body").get_attribute("data-saved0"))
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_exam_waits_for_manually_opened_paper_and_saves_without_submitting(self):
        url = await self._serve_exam(query="?highlight")
        statements = []

        def reply(request):
            data = json.loads(request["messages"][1]["content"])
            statements.append(data["question"])
            answers = [1, 3] if "质数" in data["question"] and "多选题" in data["question"] else [2]
            return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"answers": answers})}}]}

        self.server.reply = reply
        campus_url = "https://onlineweb.zhihuishu.com/onlinestuh5"
        script_release = asyncio.Event()

        async def hold_script(route):
            await script_release.wait()
            await route.fulfill(body="")

        await self.page.route(campus_url + "/slow.js", hold_script)
        await self.page.route(campus_url, lambda route: route.fulfill(
            content_type="text/html; charset=utf-8",
            body=f'<button onclick="window.open(\'{url}\')">开始答题</button>'
                 f'<script src="{campus_url}/slow.js"></script>',
        ))
        task = self._start_exam_mode()
        try:
            start_button = self.page.get_by_role("button", name="开始答题")
            await start_button.wait_for(timeout=5000)
            self.assertEqual(await self.page.evaluate("document.readyState"), "loading")
            self.assertFalse(self.server.request_received.is_set())
            async with self.page.expect_popup(timeout=5000) as popup:
                await start_button.click()
            paper = await popup.value
            await paper.get_by_text("保存成功！", exact=True).wait_for(timeout=12000)
            body = paper.locator("body")
            self.assertEqual(await body.get_attribute("data-saved0"), "1")
            self.assertEqual(await body.get_attribute("data-saved1"), "1,3")
            self.assertEqual(await body.get_attribute("data-saved2"), "")
            self.assertEqual(await body.get_attribute("data-saved3"), "2")
            self.assertIsNone(await body.get_attribute("data-submitted"))
            self.assertEqual(len(statements), 2)
            self.assertIn("选择所有质数", statements[0])
            self.assertIn("九是质数", statements[1])
        finally:
            script_release.set()
            await self.page.unroute_all(behavior="wait")
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_completed_homework_confirms_stash_after_saving_last_answer(self):
        self.set_answers([2])
        url = await self._serve_exam(query="?kind=single&highlight")
        await self.page.goto(url)

        self.assertEqual(await fill_exam(self.page, "key-for-test"), (1, 0))

        body = self.page.locator("body")
        self.assertEqual(await body.get_attribute("data-saved0"), "2")
        self.assertEqual(await body.get_attribute("data-stashed"), "2")
        self.assertIsNone(await body.get_attribute("data-submitted"))

    async def test_homework_saves_existing_selection_on_last_question_before_stashing(self):
        await self.page.goto(await self._serve_exam(query="?kind=single"))
        await self.page.get_by_text("3", exact=True).click()

        self.assertEqual(await fill_exam(self.page, "key-for-test"), (0, 0))

        self.assertEqual(await self.page.locator("body").get_attribute("data-stashed"), "1")
        self.assertFalse(self.server.request_received.is_set())

    async def test_incomplete_homework_remains_open_for_manual_review(self):
        self.set_answers([2])
        await self.page.goto(await self._serve_exam())

        self.assertEqual(await fill_exam(self.page, "key-for-test"), (2, 1))

        self.assertIsNone(await self.page.locator("body").get_attribute("data-stashed"))
        self.assertFalse(await self.page.get_by_role("dialog").is_visible())

    async def test_homework_tab_can_close_after_stash_confirmation(self):
        self.set_answers([2])
        url = await self._serve_exam(query="?kind=single")
        async with self.page.expect_popup() as popup:
            await self.page.evaluate("url => { window.open(url); }", url)
        paper = await popup.value
        await paper.wait_for_url(url)

        async with paper.expect_event("close", timeout=5000):
            self.assertEqual(await fill_exam(paper, "key-for-test"), (1, 0))

    async def test_exam_mode_tracks_paper_in_same_tab_after_campus_timeout(self):
        self.set_answers([2])
        url = await self._serve_exam("doexamination", "?kind=single")
        request_started = asyncio.Event()
        request_release = asyncio.Event()

        async def hold_campus(route):
            request_started.set()
            await request_release.wait()
            await route.abort()

        await self.page.route("https://onlineweb.zhihuishu.com/onlinestuh5", hold_campus)
        task = self._start_exam_mode()
        try:
            await asyncio.wait_for(request_started.wait(), timeout=5)
            done, _ = await asyncio.wait({task}, timeout=31)
            if done:
                await task
                self.fail("在线学堂导航超时后停止了试卷监听")
            await self.page.goto(url)
            await self.page.get_by_text("保存成功！", exact=True).wait_for(timeout=10000)
            self.assertEqual(await self.page.locator("body").get_attribute("data-saved0"), "2")
            self.assertIsNone(await self.page.locator("body").get_attribute("data-submitted"))
        finally:
            if not self.page.is_closed():
                await self.page.unroute_all(behavior="ignoreErrors")
            request_release.set()
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def test_exam_rejects_multiple_answers_on_single_choice(self):
        self.set_answers([1, 2])
        url = await self._serve_exam("doexamination", "?kind=single")
        await self.page.goto(url)
        with self.assertRaisesRegex(AnswerError, "单选"):
            await fill_exam(self.page, "key-for-test")
        self.assertEqual(await self.page.locator("input:checked").count(), 0)
        self.assertIsNone(await self.page.locator("body").get_attribute("data-saved0"))

    async def test_exam_keeps_selection_made_by_user_during_request(self):
        self.set_answers([2])
        self.server.reply_ready.clear()
        url = await self._serve_exam("doexamination", "?kind=single")
        await self.page.goto(url)
        task = asyncio.create_task(fill_exam(self.page, "key-for-test"))
        try:
            self.assertTrue(await asyncio.to_thread(self.server.request_received.wait, 5))
            await self.page.locator(".nodeLab").first.click()
            self.server.reply_ready.set()
            self.assertEqual(await asyncio.wait_for(task, timeout=5), (0, 0))
            self.assertEqual(await self.page.locator("input:checked").input_value(), "1")
            self.assertIsNone(await self.page.locator("body").get_attribute("data-saved0"))
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    async def test_exam_retries_with_new_options_after_change(self):
        self.set_answers([2])
        original_reply = self.server.reply
        self.set_answers([1])
        updated_reply = self.server.reply
        self.server.reply = lambda request: (
            updated_reply if json.loads(request["messages"][1]["content"])["options"] == ["2", "3", "4"]
            else original_reply
        )
        self.server.reply_ready.clear()
        await self.page.goto(await self._serve_exam("doexamination", "?kind=single"))
        task = asyncio.create_task(fill_exam(self.page, "key-for-test"))
        try:
            self.assertTrue(await asyncio.to_thread(self.server.request_received.wait, 5))
            await self.page.locator(".node_detail").evaluate_all("""options => {
                [options[0].textContent, options[1].textContent] = [options[1].textContent, options[0].textContent];
            }""")
            self.server.reply_ready.set()
            self.assertEqual(await asyncio.wait_for(task, timeout=5), (1, 0))
            self.assertEqual(await self.page.locator("body").get_attribute("data-saved0"), "1")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_exam_stops_after_three_retries_if_options_keep_changing(self):
        self.set_answers([2])
        reply = self.server.reply
        await self.page.goto(await self._serve_exam("doexamination", "?kind=single"))
        option = self.page.locator(".node_detail").first
        loop = asyncio.get_running_loop()
        requests = []

        def change_option(request):
            requests.append(request)
            asyncio.run_coroutine_threadsafe(
                option.evaluate("(el, value) => el.textContent = value", str(len(requests) + 4)), loop
            ).result(timeout=5)
            return reply

        self.server.reply = change_option
        with self.assertRaises(AnswerError):
            await asyncio.wait_for(fill_exam(self.page, "key-for-test"), timeout=10)
        self.assertEqual(len(requests), 4)
        self.assertEqual(await self.page.locator("input:checked").count(), 0)
