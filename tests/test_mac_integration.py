# -*- coding: utf-8 -*-
"""macOS 适配的端到端集成测试（模拟网关，不访问外网）：
  模拟网关 SSE → voiceisle_bridge.py → VoiceIsleAgent（回复/完成工具）→ 状态回调。

运行：python3 tests/test_mac_integration.py
"""
from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

if sys.platform != "darwin":
    raise unittest.SkipTest("macOS-only integration test")

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / ".deps", ROOT):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import httpx  # noqa: E402
from aiohttp import web  # noqa: E402

from voiceisle_mac_agent import VoiceIsleAgent  # noqa: E402


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class MockGateway:
    """OpenAI Responses 兼容的最小模拟网关：第 1 次返回 reply 调用，第 2 次返回 done。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.port = free_port()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.runner = None

    async def _models(self, request):
        return web.json_response({"data": [{"id": m} for m in (
            "global:deepseek-v4.1-flash", "cn:deepseek-v4.1-flash", "cn:kimi-k3.2-flash", "cn:glm-5.4",
        )]})

    async def _responses(self, request):
        body = await request.json()
        self.calls.append(body)
        n = len(self.calls)
        if n == 1:
            name, args = "reply", {"text": "你好，这是声屿测试回复", "finished": False}
        else:
            name, args = "done", {}
        args_s = json.dumps(args, ensure_ascii=False)
        item = {"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "name": name, "arguments": args_s}
        evs = [
            {"type": "response.created", "response": {"id": f"resp_{n}"}},
            {"type": "response.output_item.added", "item": {**item, "arguments": ""}},
            {"type": "response.function_call_arguments.delta", "item_id": item["id"], "delta": args_s},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {
                "id": f"resp_{n}", "status": "completed", "output": [item],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }},
        ]
        resp = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream; charset=utf-8"})
        await resp.prepare(request)
        for ev in evs:
            await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp

    def start(self) -> str:
        self.loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _run():
            asyncio.set_event_loop(self.loop)
            app = web.Application()
            app.router.add_get("/v1/models", self._models)
            app.router.add_post("/v1/responses", self._responses)
            self.runner = web.AppRunner(app)
            self.loop.run_until_complete(self.runner.setup())
            self.site = web.TCPSite(self.runner, "127.0.0.1", self.port)
            self.loop.run_until_complete(self.site.start())
            ready.set()
            self.loop.run_forever()

        threading.Thread(target=_run, name="mock-gateway", daemon=True).start()
        assert ready.wait(10), "mock gateway 未启动"
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        try:
            if self.runner is not None and self.loop is not None:
                asyncio.run_coroutine_threadsafe(self.runner.cleanup(), self.loop).result(5)
        except Exception:
            pass
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.loop.stop)


def main() -> int:
    gw = MockGateway()
    gw_url = gw.start()
    bridge_port = free_port()
    bridge_url = f"http://127.0.0.1:{bridge_port}"
    env = os.environ.copy()
    env["VOICEISLE_GATEWAY_URL"] = gw_url
    env["GATEWAY_API_KEY"] = "test-gateway-key"
    env["VOICEISLE_BRIDGE_KEY"] = "test-bridge-key"
    env["VOICEISLE_ASR_URL"] = ""
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(ROOT / ".deps"), str(ROOT), env.get("PYTHONPATH", "")) if p)
    env["PYTHONUNBUFFERED"] = "1"

    bridge_log: list[str] = []
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "voiceisle_bridge.py"), "--port", str(bridge_port)],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
    )

    def _pipe():
        for line in proc.stdout or []:
            bridge_log.append(line.rstrip("\n"))

    threading.Thread(target=_pipe, daemon=True).start()

    states: list[tuple[str, str, str]] = []
    agent = None
    ok = False
    try:
        # 等待桥接就绪
        deadline = time.time() + 25
        healthy = False
        while time.time() < deadline and proc.poll() is None:
            try:
                r = httpx.get(bridge_url + "/health", timeout=1.0)
                if r.status_code == 200:
                    healthy = True
                    break
            except Exception:
                time.sleep(0.25)
        if not healthy:
            print("FAIL: 桥接未就绪")
            print("\n".join(bridge_log[-20:]))
            return 1

        turn_events = []
        agent = VoiceIsleAgent(
            bridge_url, "test-bridge-key", model="gateway-pro", streaming=True,
            on_state=lambda s, t, sub="": states.append((s, t, sub)),
            on_turn_change=turn_events.append,
        )
        agent.start()
        agent.submit_speech("测试一下")

        deadline = time.time() + 40
        while time.time() < deadline:
            if len(gw.calls) >= 2 and states and states[-1][0] == "idle":
                break
            time.sleep(0.2)
        time.sleep(0.5)

        print(f"gateway calls: {len(gw.calls)}")
        print("states:")
        for s in states:
            print("  ", s)
        if bridge_log:
            print("bridge log tail:")
            for line in bridge_log[-8:]:
                print("  ", line)

        assert len(gw.calls) >= 2, f"期望至少 2 次网关调用，实际 {len(gw.calls)}"
        first = gw.calls[0]
        assert first.get("model"), "首个请求缺少 model"
        input_items = first.get("input") or []
        has_image = any(
            isinstance(it.get("content"), list) and any(c.get("type") == "input_image" for c in it["content"] if isinstance(c, dict))
            for it in input_items if isinstance(it, dict)
        )
        assert has_image, "首个请求未携带 input_image 截图"
        second = gw.calls[1]
        outs = [it for it in (second.get("input") or []) if isinstance(it, dict) and it.get("type") == "function_call_output"]
        assert any("已显示回复" in str(it.get("output", "")) for it in outs), "第二次请求缺少 reply 工具输出"
        assert any(t == "ok" or "done" in sub for _, t, sub in states) or states[-1][0] in ("idle", "readonly"), "缺少完成状态回调"
        ok = True
        print("PASS: 桥接→代理→模拟网关 端到端链路正常")
        return 0
    finally:
        try:
            if agent is not None:
                agent.stop()
        except Exception:
            pass
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except Exception:
                proc.kill()
        gw.stop()


if __name__ == "__main__":
    sys.exit(main())
