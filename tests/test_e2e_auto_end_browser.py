# -*- coding: utf-8 -*-
"""浏览器端到端：演练自动结束。

这是"自动结束会话"唯一能被自动化守住的回归点。此前这条链路只有
$TEMP 下的一次性脚本，改坏了也没人拦得住——而它恰恰是最容易坏的地方：
判定在模型侧、收口在后端、前端还要负责把报告刷出来，三处任何一处
改动都可能让会话停在 active。

跑法：
    # 先起前后端
    D:\\anaconda3\\python.exe run_backend.py
    D:\\anaconda3\\python.exe run_frontend.py
    # 再跑
    D:\\anaconda3\\python.exe -m pytest tests/test_e2e_auto_end_browser.py -v

没装 playwright 或者服务没起来时自动 skip，不会让没环境的机器红灯。
"""
from __future__ import annotations

import os
import time

import pytest

FRONTEND = os.getenv("E2E_FRONTEND_URL", "http://localhost:5173")
BACKEND = os.getenv("E2E_BACKEND_URL", "http://127.0.0.1:8000")
SHOTS = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".screenshots")

pytestmark = pytest.mark.e2e

# 顾客消息：逐步推进到成交。每一轮都是真实的 LLM 调用，
# 所以这个用例天然慢（每轮 5-40s，整场 1-3 分钟）。
MESSAGES = [
    "你好，我想买个包上下班用，预算两万左右。",
    "Speedy 25 和 Neverfull 我该选哪个？",
    "我主要担心太贵了，两万多真的值吗？",
    "你这么一说我明白了，工艺和售后确实有价值。",
    "嗯，我想想……好，我决定买 Speedy 25 了。",
    "麻烦帮我包起来吧。",
]

# 收尾话术：顾客还在犹豫时继续推。
#
# 为什么需要它：上面那 6 句只负责把对话推到"临门一脚"，但**顾客不一定
# 每次都点头**。实测同一句"麻烦帮我包起来吧"，顾客这次答
# "先别包，我还没决定呢……但我还想再看看细节"，下次就直接成交了。
#
# 关键：顾客没点头，**自动结束本来就不该触发**——所以这种失败是"脚本假设
# 太强"，不是产品逻辑有问题（run 14 就死在这）。补收尾话术后，
# 顾客一旦点头，后端照样收口，全程依然不点"结束演练"按钮，
# 这个用例要守的东西一点没变。
CLOSERS = [
    "好的，那我就决定买这个了，麻烦帮我包起来。",
    "我想清楚了，就它了，帮我包起来吧。",
    "不用再考虑了，我现在就下单这个款。",
]


def _service_up(url: str) -> bool:
    import urllib.request

    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status < 500
    except Exception:
        return False


def _playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401

        return True
    except Exception:
        return False


@pytest.fixture(scope="module")
def page_factory():
    if not _playwright_available():
        pytest.skip("playwright not installed")
    if not _service_up(BACKEND + "/api/health"):
        pytest.skip(f"backend not reachable at {BACKEND}")
    if not _service_up(FRONTEND):
        pytest.skip(f"frontend not reachable at {FRONTEND}")

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1440, "height": 960})
        yield ctx
        browser.close()


def test_practice_auto_ends_without_clicking_finish(page_factory):
    """成交后应当**自动**结束并出报告，全程不点"结束演练"。"""
    page = page_factory.new_page()
    bad: list[tuple[int, str]] = []
    errors: list[str] = []
    sse_bodies: list[str] = []

    def on_response(r):
        if r.status >= 400:
            bad.append((r.status, r.url))
        if "/api/chat/stream" in r.url:
            try:
                sse_bodies.append(r.text())
            except Exception:
                pass

    page.on("response", on_response)
    page.on("pageerror", lambda e: errors.append("pageerror: " + str(e)))
    page.on(
        "console",
        lambda m: errors.append("console.error: " + m.text) if m.type == "error" else None,
    )

    # 记录每一次点击，用来证明"结束演练"按钮从没被点过
    page.add_init_script(
        """
        window.__clicks = [];
        document.addEventListener('click', function (e) {
          var t = e.target.closest('button, a, .restart-btn, .primary-action, .scenario-card');
          window.__clicks.push(
            t ? t.tagName + '.' + String(t.className || '').trim().replace(/\\s+/g, '.') : 'UNKNOWN'
          );
        }, true);
        """
    )

    suffix = str(int(time.time()))
    student_name = f"E2E自动结束学员{suffix}"
    student_id = f"E2E-AUTO-{suffix}"

    page.goto(FRONTEND, wait_until="networkidle", timeout=60000)

    # 学员信息
    page.click(".primary-action")
    page.wait_for_selector("input[placeholder='请输入你的姓名']", timeout=20000)
    page.fill("input[placeholder='请输入你的姓名']", student_name)
    page.fill("input[placeholder='请输入你的学号']", student_id)
    # 班级是必填项（2026-12-05 优化）：此前选填，库里 37/45 个学员的
    # class_name 是 NULL，按班级统计失真。
    page.fill("input[placeholder='例如 2026 销售 3 班']", "E2E 验收班")
    page.click("button.btn-primary")

    # 选场景
    page.wait_for_selector(".scenario-card", timeout=20000)
    cards = page.locator(".scenario-card")
    target = None
    for i in range(cards.count()):
        if "犹豫" in cards.nth(i).locator(".scenario-title").inner_text():
            target = cards.nth(i)
            break
    if target is None:
        pytest.skip("scenario card not found")
    target.click()
    page.wait_for_selector("textarea.chat-input", timeout=120000)
    page.wait_for_timeout(4000)

    # 多轮对话，逼成交
    auto_fired = False
    script = MESSAGES + CLOSERS
    for idx, msg in enumerate(script):
        if page.locator(".evaluation-card").count():
            auto_fired = True
            break
        try:
            page.fill("textarea.chat-input", msg)
            page.click("button.send-btn")
        except Exception as exc:
            # 输入框在流式期间是 disabled 的（甚至会被卸载）——
            # 这说明上一轮还没结束或已经切走了。
            if page.locator(".evaluation-card").count():
                auto_fired = True
                break
            raise AssertionError(f"第 {idx + 1} 条消息没发出去: {exc}") from exc
        try:
            # 阶段 1：确认本轮真的开始了（发送按钮变成 stop-btn）。
            # 少了这一步就会踩下面的坑：顾客气泡是**请求发出那一刻**就插入的，
            # 所以 .message 计数立刻 +2，用计数判断"这轮结束"会提前放行，
            # 下一条消息就撞上还没解禁的输入框。
            page.wait_for_function(
                "() => { var b = document.querySelector('button.send-btn');"
                " return !b || b.classList.contains('stop-btn'); }",
                timeout=60000,
            )
            # 阶段 2：等本轮结束（或页面已经切到评价视图）。
            page.wait_for_function(
                "() => { var b = document.querySelector('button.send-btn');"
                " return !!document.querySelector('.evaluation-card')"
                " || (b && !b.classList.contains('stop-btn')); }",
                timeout=300000,
            )
        except Exception:
            pass
        page.wait_for_timeout(2000)
        if page.locator(".evaluation-card").count():
            auto_fired = True
            break

    if not auto_fired:
        # 给最后一次机会：自动结束是 1200ms 定时器 + 后端收口，慢一点也该到
        try:
            page.wait_for_selector(".evaluation-card", timeout=120000)
            auto_fired = True
        except Exception:
            pass

    assert auto_fired, (
        "演练没有自动结束：.evaluation-card 未出现。"
        f" 最后一条顾客回复：{(page.locator('.message').all_inner_texts() or ['<无>'])[-1][:200]}"
    )

    # 等报告渲染出来
    page.wait_for_selector(".dim-panel .dim-row", timeout=600000)
    page.wait_for_timeout(2000)

    # 关键断言 1：SSE done 事件带自动结束标记
    done_payloads = [
        line
        for body in sse_bodies
        for line in body.splitlines()
        if '"auto_end"' in line or '"purchase_detected"' in line
    ]
    assert done_payloads, "SSE done 事件里没有 auto_end / purchase_detected"
    assert any('"auto_end":true' in p or '"auto_end": true' in p for p in done_payloads), (
        f"done 事件里 auto_end 不为 true: {done_payloads}"
    )

    # 关键断言 2：没有点过"结束演练"（restart-btn）
    # 必须从页面把点击记录读回来——只看 Python 端的空列表等于没断言。
    clicks = page.evaluate("() => window.__clicks || []")
    assert clicks, "点击记录为空，init_script 没生效，断言不可信"
    assert not any("restart-btn" in c for c in clicks), (
        f"点了结束演练按钮，自动结束断言无效: {clicks}"
    )

    # 关键断言 3：页面上没有错误横幅、没有非 2xx、没有 JS 错误
    assert page.locator(".error-banner").count() == 0, "页面出现错误横幅"
    assert not bad, f"出现非 2xx 响应: {bad}"
    assert not errors, f"出现 JS 错误: {errors}"

    # 关键断言 4：自动结束的提示可见
    assert page.locator(".auto-end-banner").count() == 1, "自动结束横幅没有出现"

    # 关键断言 5：数据库回读显示报告已入库
    verify = page.locator(".db-verify").inner_text()
    assert student_name in verify, f"数据库回读里没有学员姓名: {verify}"
    assert "报告 1 份" in verify, f"数据库回读显示报告份数不对: {verify}"

    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, "e2e_auto_end_report.png"), full_page=True)
