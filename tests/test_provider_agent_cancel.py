"""Provider agent: a cancelled request stops the engine and holds its slot until it has stopped."""

import asyncio
import threading

from inference_exchange.config import ProviderConfig
from inference_exchange.provider.agent import ProviderAgent
from inference_exchange.shared.protocol import InferenceRequest


class SlowEngine:
    """Yields one token per 20 ms until stopped. Records when generation really ends."""

    model_name = "m"

    def __init__(self):
        self.started = threading.Event()
        self.finished = threading.Event()
        self.tokens = 0

    def generate_stream(self, messages, max_tokens=256, temperature=0.7):
        self.started.set()
        try:
            for _ in range(500):  # 10 s if nobody stops it
                threading.Event().wait(0.02)
                self.tokens += 1
                yield "t"
        finally:
            self.finished.set()


class Socket:
    def __init__(self):
        self.sent = []

    async def send(self, raw):
        self.sent.append(raw)


async def test_cancel_stops_generation_and_keeps_the_slot_until_it_stops():
    engine = SlowEngine()
    agent = ProviderAgent(ProviderConfig(), engine)
    req = InferenceRequest(request_id="r1", model="m", messages=[{"role": "user", "content": "x"}])
    task = asyncio.create_task(agent._handle_inference(Socket(), req))
    await asyncio.get_running_loop().run_in_executor(None, engine.started.wait, 2)
    assert agent._active_requests == 1

    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    # The slot is free only once the engine thread is done.
    assert engine.finished.is_set()
    assert agent._active_requests == 0
    stopped_at = engine.tokens
    await asyncio.sleep(0.1)
    assert engine.tokens == stopped_at < 100  # nothing keeps generating in the background


async def test_tokens_stream_while_the_engine_runs():
    engine = SlowEngine()
    agent = ProviderAgent(ProviderConfig(), engine)
    ws = Socket()
    req = InferenceRequest(request_id="r1", model="m", messages=[{"role": "user", "content": "x"}])
    task = asyncio.create_task(agent._handle_inference(ws, req))
    await asyncio.sleep(0.3)
    assert len(ws.sent) > 0 and not engine.finished.is_set()  # chunks before the end
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
