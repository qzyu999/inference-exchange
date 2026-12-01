"""A scriptable OpenAI-compatible vendor for tests and test mode (decision 0010).

It is a real HTTP server on 127.0.0.1. Each request runs the current `behavior`,
one of: ok, bad_usage, no_usage, http_429, http_500, http_401, timeout,
drop_stream, slow. It records every call it received, which stands in for the
vendor's own usage export in reconciliation tests.
"""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

TOKENS = ["Hello", " from", " the", " vendor"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class MockVendor:
    def __init__(self, key: str = "sk-mock-vendor"):
        self.key = key
        self.behavior = "ok"
        self.calls: list[dict] = []
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self._server = uvicorn.Server(uvicorn.Config(self._app(), host="127.0.0.1", port=self.port,
                                                     log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self) -> "MockVendor":
        self._thread.start()
        deadline = time.time() + 10
        while not self._server.started and time.time() < deadline:
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)

    def _usage(self, body: dict, completion: int) -> dict:
        prompt = sum(len(m.get("content", "")) for m in body.get("messages", [])) // 4 + 1
        if self.behavior == "bad_usage":
            return {"prompt_tokens": prompt, "completion_tokens": 1_000_000, "total_tokens": 1_000_000 + prompt}
        return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}

    def _app(self) -> FastAPI:
        app = FastAPI()

        @app.post("/v1/chat/completions")
        async def chat(request: Request):
            body = await request.json()
            self.calls.append({"model": body.get("model"), "stream": body.get("stream", False),
                               "max_tokens": body.get("max_tokens"), "at": time.time(),
                               "auth_ok": request.headers.get("authorization") == f"Bearer {self.key}",
                               "fields": sorted(body)})
            if request.headers.get("authorization") != f"Bearer {self.key}" or self.behavior == "http_401":
                return JSONResponse({"error": {"message": "invalid key"}}, status_code=401)
            if self.behavior == "http_429":
                return JSONResponse({"error": {"message": "rate limited"}}, status_code=429)
            if self.behavior == "http_500":
                return JSONResponse({"error": {"message": "internal error"}}, status_code=500)
            if self.behavior == "timeout":
                await asyncio.sleep(3600)
            n = min(len(TOKENS), body.get("max_tokens") or len(TOKENS))
            if not body.get("stream"):
                if self.behavior == "slow":
                    await asyncio.sleep(1.0)
                out = {"id": "cmpl-mock", "object": "chat.completion", "model": body["model"],
                       "choices": [{"index": 0, "message": {"role": "assistant", "content": "".join(TOKENS[:n])},
                                    "finish_reason": "stop"}]}
                if self.behavior != "no_usage":
                    out["usage"] = self._usage(body, n)
                return out

            async def events():
                for i, tok in enumerate(TOKENS[:n]):
                    if self.behavior == "drop_stream" and i == 2:
                        raise RuntimeError("connection reset")
                    if self.behavior == "slow":
                        await asyncio.sleep(0.3)
                    yield "data: " + json.dumps({"id": "cmpl-mock", "object": "chat.completion.chunk",
                                                 "choices": [{"index": 0, "delta": {"content": tok},
                                                              "finish_reason": None}]}) + "\n\n"
                yield "data: " + json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}) + "\n\n"
                if self.behavior != "no_usage" and (body.get("stream_options") or {}).get("include_usage"):
                    yield "data: " + json.dumps({"choices": [], "usage": self._usage(body, n)}) + "\n\n"
                yield "data: [DONE]\n\n"

            return StreamingResponse(events(), media_type="text/event-stream")

        return app
