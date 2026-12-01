"""Transport for OpenAI-compatible chat completions (DeepInfra, Novita, Together, Fireworks...).

Only the fields IE supports are forwarded. Error text from the vendor is
never passed to the client or logged; only a status and a reason code are.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx

from .base import Accepted, Done, Event, Failed, Output, Rejected

# Statuses that mean the vendor refused the call before doing work.
DEFINITE_REJECTIONS = {400, 401, 403, 404, 413, 422, 429}
MAX_SSE_LINE = 1 << 20


class OpenAICompatible:
    def __init__(self, *, base_url: str, api_key: str, timeout_seconds: float = 120.0,
                 connect_timeout: float = 5.0):
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._key = api_key
        self._timeout = httpx.Timeout(timeout_seconds, connect=connect_timeout)

    def __repr__(self) -> str:
        return f"OpenAICompatible({self._url!r})"  # never the key

    async def run(self, *, model: str, messages: list[dict], max_tokens: int, temperature: float,
                  stream: bool) -> AsyncIterator[Event]:
        body = {"model": model, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature, "stream": stream}
        if stream:
            body["stream_options"] = {"include_usage": True}
        headers = {"authorization": f"Bearer {self._key}", "content-type": "application/json"}
        accepted = False
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                async with client.stream("POST", self._url, json=body, headers=headers) as resp:
                    if resp.status_code >= 400:
                        await resp.aclose()
                        if resp.status_code in DEFINITE_REJECTIONS:
                            yield Rejected(resp.status_code, f"vendor_http_{resp.status_code}")
                        else:
                            yield Failed(f"vendor_http_{resp.status_code}")
                        return
                    accepted = True
                    yield Accepted()
                    if stream:
                        async for ev in self._sse(resp):
                            yield ev
                    else:
                        raw = await resp.aread()
                        try:
                            data = json.loads(raw)
                            text = data["choices"][0]["message"].get("content") or ""
                        except (ValueError, KeyError, IndexError, TypeError):
                            yield Failed("vendor_bad_response")
                            return
                        if text:
                            yield Output(text)
                        yield Done(data.get("usage"))
        except httpx.ConnectError:
            yield Rejected(0, "vendor_unreachable")  # no connection, so no call reached the vendor
        except httpx.TimeoutException:
            yield Failed("vendor_timeout")
        except httpx.HTTPError:
            yield Failed("vendor_stream_broken" if accepted else "vendor_transport_error")

    async def _sse(self, resp) -> AsyncIterator[Event]:
        usage = None
        async for line in resp.aiter_lines():
            if len(line) > MAX_SSE_LINE:
                yield Failed("vendor_bad_response")
                return
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                yield Done(usage)
                return
            try:
                chunk = json.loads(payload)
            except ValueError:
                yield Failed("vendor_bad_response")
                return
            if chunk.get("usage"):
                usage = chunk["usage"]
            for choice in chunk.get("choices") or []:
                text = (choice.get("delta") or {}).get("content")
                if text:
                    yield Output(text)
        yield Failed("vendor_stream_broken")  # the stream ended without [DONE]
