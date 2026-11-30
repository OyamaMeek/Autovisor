import asyncio
import base64
import json
import os
import struct
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

from playwright.async_api import async_playwright

from modules.captcha import (
    CaptchaError,
    CaptchaUnavailable,
    PointChallenge,
    PointPrediction,
    SliderChallenge,
    SliderPrediction,
    build_prompt,
    build_slider_prompt,
    parse_gap,
    parse_point,
    png_size,
    request_gap,
    request_point,
    solve_auto_captcha,
    solve_challenge,
    solve_gap_challenge,
    solve_point_captcha,
    solve_slider_captcha,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def fake_png(width: int, height: int, marker: bytes = b"") -> bytes:
    header = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )
    return header + marker


class PngSizeTests(unittest.TestCase):
    def test_reads_dimensions_from_ihdr(self):
        self.assertEqual(png_size(fake_png(285, 245)), (285, 245))
        self.assertEqual(png_size(PNG_1X1), (1, 1))

    def test_rejects_non_png_and_invalid_sizes(self):
        for data in (b"", b"GIF89a" + b"\x00" * 20, fake_png(0, 10)):
            with self.subTest(data=data[:16]), self.assertRaises(CaptchaError):
                png_size(data)


class ParsePointTests(unittest.TestCase):
    def test_accepts_plain_json_and_markdown_fence(self):
        self.assertEqual(
            parse_point('{"x": 143, "y": 160, "letter": "P"}', 285, 245),
            PointPrediction(143, 160, "P"),
        )
        fence = chr(96) * 3
        text = fence + 'json\n{"x": 12, "y": 34}\n' + fence
        self.assertEqual(
            parse_point(text, 285, 245),
            PointPrediction(12, 34, ""),
        )

    def test_uses_bbox_center_when_coordinates_are_missing(self):
        self.assertEqual(
            parse_point('{"bbox": [120, 133, 173, 203]}', 285, 245),
            PointPrediction(146, 168, ""),
        )

    def test_rounds_float_coordinates(self):
        self.assertEqual(
            parse_point('{"x": 1.6, "y": 2.2, "letter": "P"}', 285, 245),
            PointPrediction(2, 2, "P"),
        )

    def test_rejects_missing_out_of_range_and_wrong_types(self):
        invalid = (
            "",
            "选 P",
            "[]",
            '{"y": 1}',
            '{"x": 285, "y": 10}',
            '{"x": 10, "y": -1}',
            '{"x": true, "y": 10}',
            '{"x": "10", "y": 10}',
            '{"bbox": [1, 2, 3]}',
        )
        for text in invalid:
            with self.subTest(text=text), self.assertRaises(CaptchaError):
                parse_point(text, 285, 245)

    def test_prompt_states_exact_image_size_and_bounds(self):
        prompt = build_prompt("请点击黄色大写T朝向一样的大写P", 285, 245)
        self.assertIn("285x245", prompt)
        self.assertIn("284", prompt)
        self.assertIn("244", prompt)
        self.assertIn("点击指令", prompt)


class _VisionHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.request = (self.path, self.headers["Authorization"], request)
        reply = self.server.reply
        body = json.dumps(reply).encode("utf-8")
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class RequestPointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _VisionHandler)
        self.server.status = 200
        self.server.reply = {
            "choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"x": 143, "y": 160, "letter": "P"}),
            }}]
        }
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/chat/completions"

    async def test_posts_image_and_parses_coordinates(self):
        prediction = await request_point(
            "key-for-test",
            fake_png(285, 245),
            "请点击黄色大写T朝向一样的大写P",
            285,
            245,
            url=self.url,
        )
        self.assertEqual(prediction, PointPrediction(143, 160, "P"))
        path, authorization, request = self.server.request
        self.assertEqual(path, "/chat/completions")
        self.assertEqual(authorization, "Bearer key-for-test")
        self.assertEqual(request["model"], "deepseek-flash")
        self.assertEqual(request["thinking"], {"type": "disabled"})
        self.assertEqual(request["response_format"], {"type": "json_object"})
        text = request["messages"][1]["content"][0]["text"]
        self.assertIn("285x245", text)
        self.assertIn("请点击黄色大写T朝向一样的大写P", text)
        image_url = request["messages"][1]["content"][1]["image_url"]["url"]
        self.assertTrue(image_url.startswith("data:image/png;base64,"))

    async def test_maps_http_failures_to_unavailable(self):
        for status, message in ((401, "认证失败"), (402, "余额不足"), (429, "频率")):
            with self.subTest(status=status):
                self.server.status = status
                with self.assertRaisesRegex(CaptchaUnavailable, message):
                    await request_point(
                        "key-for-test", fake_png(10, 10), "点击P", 10, 10, url=self.url
                    )

    async def test_rejects_unfinished_response(self):
        self.server.status = 200
        self.server.reply = {"choices": [{
            "finish_reason": "length",
            "message": {"content": json.dumps({"x": 1, "y": 1})},
        }]}
        with self.assertRaisesRegex(CaptchaError, "未完成"):
            await request_point(
                "key-for-test", fake_png(10, 10), "点击P", 10, 10, url=self.url
            )


def make_challenge(
    marker: bytes,
    clicks: list[tuple[float, float]],
    *,
    instruction: str = "请点击黄色大写T朝向一样的大写P",
    close_on_click: bool = True,
    next_challenge: PointChallenge | None = None,
) -> tuple[PointChallenge, dict]:
    state = {"open": True}

    async def click(css_x: float, css_y: float) -> None:
        clicks.append((css_x, css_y))
        if close_on_click:
            state["open"] = False

    async def is_open() -> bool:
        return state["open"]

    async def refresh() -> PointChallenge | None:
        return next_challenge

    challenge = PointChallenge(
        instruction=instruction,
        width=100,
        height=100,
        png=marker,
        to_css=lambda x, y: (float(x), float(y)),
        click=click,
        is_open=is_open,
        refresh=refresh,
    )
    return challenge, state


class SolveChallengeTests(unittest.IsolatedAsyncioTestCase):
    async def test_clicks_predicted_point_and_reports_success(self):
        clicks: list[tuple[float, float]] = []
        challenge, _ = make_challenge(fake_png(100, 100, b"a"), clicks)

        async def request(item):
            return PointPrediction(10, 20, "P")

        result = await solve_challenge(
            challenge, request, settle=0.01, poll=0.005
        )
        self.assertTrue(result.solved)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(clicks, [(10.0, 20.0)])

    async def test_retries_on_refreshed_challenge(self):
        clicks: list[tuple[float, float]] = []
        second, _ = make_challenge(fake_png(100, 100, b"b"), clicks)
        first, _ = make_challenge(
            fake_png(100, 100, b"a"),
            clicks,
            close_on_click=False,
            next_challenge=second,
        )
        calls = []

        async def request(item):
            calls.append(item.png)
            return PointPrediction(len(calls), 5, "P")

        result = await solve_challenge(
            first, request, settle=0.01, poll=0.005
        )
        self.assertTrue(result.solved)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(clicks, [(1.0, 5.0), (2.0, 5.0)])

    async def test_returns_failure_after_max_attempts_without_refresh(self):
        clicks: list[tuple[float, float]] = []
        challenge, _ = make_challenge(
            fake_png(100, 100, b"a"), clicks, close_on_click=False
        )
        calls = []

        async def request(item):
            calls.append(item.png)
            return PointPrediction(1, 1, "P")

        result = await solve_challenge(
            challenge, request, max_attempts=3, settle=0.01, poll=0.005
        )
        self.assertFalse(result.solved)
        self.assertEqual(result.attempts, 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(clicks), 3)

    async def test_stops_on_unavailable_api(self):
        clicks: list[tuple[float, float]] = []
        challenge, _ = make_challenge(fake_png(100, 100, b"a"), clicks)

        async def request(item):
            raise CaptchaUnavailable("DeepSeek API Key 认证失败")

        result = await solve_challenge(
            challenge, request, settle=0.01, poll=0.005
        )
        self.assertFalse(result.solved)
        self.assertEqual(result.attempts, 1)
        self.assertIn("认证失败", result.error)

    async def test_retries_invalid_prediction(self):
        clicks: list[tuple[float, float]] = []
        challenge, _ = make_challenge(fake_png(100, 100, b"a"), clicks)
        calls = []

        async def request(item):
            calls.append(1)
            if len(calls) == 1:
                raise CaptchaError("坐标越界")
            return PointPrediction(5, 6, "P")

        result = await solve_challenge(
            challenge, request, settle=0.01, poll=0.005
        )
        self.assertTrue(result.solved)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(calls), 2)


class SolvePointCaptchaConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_skips_without_enable_flag_or_key(self):
        page = object()
        self.assertFalse(await solve_point_captcha(
            page, SimpleNamespace(enableAutoCaptcha=False, deepseek_api_key="key")
        ))
        self.assertFalse(await solve_point_captcha(
            page, SimpleNamespace(enableAutoCaptcha=True, deepseek_api_key="")
        ))

    async def test_skips_invalid_key(self):
        self.assertFalse(await solve_point_captcha(
            object(),
            SimpleNamespace(enableAutoCaptcha=True, deepseek_api_key="key\ninvalid"),
        ))


class ParseGapTests(unittest.TestCase):
    def test_accepts_plain_json_and_bbox(self):
        self.assertEqual(
            parse_gap('{"x1": 120, "y1": 40, "x2": 180, "y2": 120}', 400, 200),
            SliderPrediction(120, 40, 180, 120),
        )
        self.assertEqual(
            parse_gap('{"bbox": [10, 20, 50, 60]}', 400, 200).left,
            10,
        )

    def test_rounds_float_coordinates(self):
        self.assertEqual(
            parse_gap('{"x1": 119.6, "y1": 39.4, "x2": 180.2, "y2": 120.7}', 400, 200),
            SliderPrediction(120, 39, 180, 121),
        )

    def test_rejects_invalid_payloads(self):
        invalid = (
            "",
            "not json",
            '{"x1": 10}',
            '{"x1": 300, "y1": 10, "x2": 500, "y2": 90}',
            '{"x1": 200, "y1": 10, "x2": 100, "y2": 90}',
            '{"x1": 100, "y1": 10, "x2": 104, "y2": 90}',
            '[1, 2, 3, 4]',
        )
        for text in invalid:
            with self.subTest(text=text), self.assertRaises(CaptchaError):
                parse_gap(text, 400, 200)

    def test_prompt_states_size_and_gap_markers(self):
        prompt = build_slider_prompt(400, 200)
        self.assertIn("400x200", prompt)
        self.assertIn("缺口", prompt)


class RequestGapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _VisionHandler)
        self.server.status = 200
        self.server.reply = {"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"x1": 188, "y1": 62, "x2": 248, "y2": 142}),
        }}]}
        thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/chat/completions"

    async def test_posts_background_and_parses_gap(self):
        prediction = await request_gap(
            "key-for-test", fake_png(400, 200), 400, 200, url=self.url
        )
        self.assertEqual(prediction, SliderPrediction(188, 62, 248, 142))
        _, authorization, request = self.server.request
        self.assertEqual(authorization, "Bearer key-for-test")
        text = request["messages"][1]["content"][0]["text"]
        self.assertIn("400x200", text)

    async def test_maps_http_failure_to_unavailable(self):
        self.server.status = 401
        with self.assertRaisesRegex(CaptchaUnavailable, "认证失败"):
            await request_gap(
                "key-for-test", fake_png(400, 200), 400, 200, url=self.url
            )


def make_slider_challenge(
    png: bytes,
    *,
    close_on_drag: bool = True,
    next_challenge: SliderChallenge | None = None,
    drag_error: str = "",
    max_distance: float = 360.0,
) -> tuple[SliderChallenge, list[float], dict]:
    state = {"open": True}
    drags: list[float] = []

    async def drag(distance: float) -> None:
        drags.append(distance)
        if drag_error:
            raise CaptchaError(drag_error)
        if close_on_drag:
            state["open"] = False

    async def is_open() -> bool:
        return state["open"]

    async def refresh() -> SliderChallenge | None:
        return next_challenge

    challenge = SliderChallenge(
        width=400,
        height=200,
        png=png,
        max_distance=max_distance,
        to_css=lambda x: float(x),
        drag=drag,
        is_open=is_open,
        refresh=refresh,
    )
    return challenge, drags, state


class SolveGapChallengeTests(unittest.IsolatedAsyncioTestCase):
    async def test_drags_gap_left_plus_bias(self):
        challenge, drags, _ = make_slider_challenge(b"a")

        async def request(item):
            return SliderPrediction(120, 40, 180, 120)

        result = await solve_gap_challenge(
            challenge, request, settle=0.01, poll=0.005
        )
        self.assertTrue(result.solved)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(drags, [136.0])

    async def test_clamps_distance_to_track(self):
        challenge, drags, _ = make_slider_challenge(b"a", max_distance=200.0)

        async def request(item):
            return SliderPrediction(390, 40, 440, 120)

        result = await solve_gap_challenge(
            challenge, request, settle=0.01, poll=0.005
        )
        self.assertTrue(result.solved)
        self.assertEqual(drags, [200.0])

    async def test_retries_after_refreshed_image(self):
        second, drags, _ = make_slider_challenge(b"b")
        first, _, _ = make_slider_challenge(
            b"a", close_on_drag=False, next_challenge=second
        )
        calls = []

        async def request(item):
            calls.append(item.png)
            return SliderPrediction(60, 20, 120, 100)

        result = await solve_gap_challenge(
            first, request, settle=0.01, poll=0.005
        )
        self.assertTrue(result.solved)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(calls), 2)
        self.assertEqual(drags, [76.0])

    async def test_returns_failure_without_progress(self):
        challenge, drags, _ = make_slider_challenge(b"a", close_on_drag=False)

        async def request(item):
            return SliderPrediction(60, 20, 120, 100)

        result = await solve_gap_challenge(
            challenge, request, max_attempts=2, settle=0.01, poll=0.005
        )
        self.assertFalse(result.solved)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(drags), 2)
        self.assertIn("未消失", result.error)

    async def test_treats_drag_error_on_closed_popup_as_success(self):
        challenge, _, state = make_slider_challenge(b"a", drag_error="拖动滑块失败：断开")
        state["open"] = False

        async def request(item):
            return SliderPrediction(60, 20, 120, 100)

        result = await solve_gap_challenge(
            challenge, request, settle=0.01, poll=0.005
        )
        self.assertTrue(result.solved)

    async def test_stops_on_unavailable_api(self):
        challenge, drags, _ = make_slider_challenge(b"a")

        async def request(item):
            raise CaptchaUnavailable("DeepSeek API Key 认证失败")

        result = await solve_gap_challenge(
            challenge, request, settle=0.01, poll=0.005
        )
        self.assertFalse(result.solved)
        self.assertEqual(result.attempts, 1)
        self.assertEqual(drags, [])
        self.assertIn("认证失败", result.error)


class SolveAutoCaptchaConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_slider_and_auto_skip_without_enable_flag_or_key(self):
        for config in (
            SimpleNamespace(enableAutoCaptcha=False, deepseek_api_key="key"),
            SimpleNamespace(enableAutoCaptcha=True, deepseek_api_key=""),
            SimpleNamespace(enableAutoCaptcha=True, deepseek_api_key="key\ninvalid"),
        ):
            with self.subTest(config=config):
                self.assertFalse(await solve_auto_captcha(object(), config))
                self.assertFalse(await solve_slider_captcha(object(), config))


@unittest.skipUnless(
    os.environ.get("AUTOVISOR_TEST_BROWSER") == "1",
    "需要显式启用真实浏览器测试",
)
class BrowserCaptchaTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.playwright = await async_playwright().start()
        self.addAsyncCleanup(self.playwright.stop)
        self.browser = await self.playwright.chromium.launch(channel="chrome", headless=True)
        self.addAsyncCleanup(self.browser.close)
        self.page = await self.browser.new_page()

    async def test_reads_modal_and_clicks_target(self):
        source = base64.b64encode(PNG_1X1).decode("ascii")
        await self.page.set_content(f"""
            <style>body {{ margin: 0; }}</style>
            <div class="yidun_modal" style="position: absolute; left: 100px; top: 100px; width: 200px;">
              <img class="yidun_bg-img" src="data:image/png;base64,{source}"
                   style="width: 200px; height: 100px; display: block;">
              <div class="yidun_tips">请点击黄色大写T朝向一样的大写P</div>
            </div>
            <script>
              document.querySelector('.yidun_bg-img').addEventListener('click', (event) => {{
                window.__captchaClick = {{ x: event.clientX, y: event.clientY }};
                document.querySelector('.yidun_modal').remove();
              }});
            </script>
        """)

        async def request(challenge):
            self.assertEqual(challenge.instruction, "请点击黄色大写T朝向一样的大写P")
            self.assertEqual((challenge.width, challenge.height), (200, 100))
            return PointPrediction(50, 25, "P")

        config = SimpleNamespace(enableAutoCaptcha=True, deepseek_api_key="key-for-test")
        self.assertTrue(await solve_point_captcha(self.page, config, request=request))
        click = await self.page.evaluate("window.__captchaClick")
        self.assertAlmostEqual(click["x"], 150.5, delta=2)
        self.assertAlmostEqual(click["y"], 125.5, delta=2)
        self.assertFalse(await self.page.locator(".yidun_modal").count())
