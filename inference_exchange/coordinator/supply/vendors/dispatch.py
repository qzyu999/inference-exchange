"""Run one vendor attempt and feed its events to the request path as hub frames.

The paid route reads provider frames from a queue (paid/route.py). A vendor
attempt fills the same kind of queue, so one tested lifecycle serves both
kinds of supply (decision 0011). This module also owns the vendor-only rules:

- the attempt row commits before the call (BILL-023);
- a definite rejection before acceptance is free and leaves no cost item;
- any other failure releases the hold with a possible-cost item;
- the same call is never sent twice.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field

from inference_exchange.shared.protocol import InferenceDone, InferenceError, InferenceResponseChunk

from .base import Accepted, Done, Failed, Output, Rejected

logger = logging.getLogger(__name__)


@dataclass
class VendorRun:
    """What the route needs to know about the attempt after the queue ends."""
    vendor_id: str
    attempt_no: int
    rejected_status: int | None = None
    possible_cost: bool = False
    usage_missing: bool = False
    task: asyncio.Task | None = field(default=None, repr=False)

    def cancel(self) -> None:
        if self.task is not None and not self.task.done():
            self.task.cancel()


def _usage_frame(request_id: str, usage: dict) -> InferenceDone:
    details = usage.get("prompt_tokens_details") or {}
    return InferenceDone(
        request_id=request_id,
        input_tokens=usage.get("prompt_tokens") if isinstance(usage.get("prompt_tokens"), int) else -1,
        tokens_generated=usage.get("completion_tokens") if isinstance(usage.get("completion_tokens"), int) else -1,
        cached_tokens=details.get("cached_tokens") or usage.get("cached_tokens") or 0,
    )


def start(*, request_id: str, offer, attempt_no: int, messages: list[dict], max_tokens: int,
          temperature: float, stream: bool, wallet, breaker) -> tuple[asyncio.Queue, VendorRun]:
    queue: asyncio.Queue = asyncio.Queue(maxsize=2048)
    run = VendorRun(vendor_id=offer.vendor_id, attempt_no=attempt_no)

    async def go():
        try:
            async for ev in offer.client().run(model=offer.vendor_model, messages=messages,
                                               max_tokens=max_tokens, temperature=temperature, stream=stream):
                if isinstance(ev, Accepted):
                    await asyncio.to_thread(wallet.mark_attempt, request_id, attempt_no, dispatch="accepted")
                elif isinstance(ev, Output):
                    await queue.put(InferenceResponseChunk(request_id=request_id, token=ev.text))
                elif isinstance(ev, Done):
                    breaker.success(offer.vendor_id)
                    await asyncio.to_thread(wallet.mark_attempt, request_id, attempt_no, dispatch="final",
                                            result="done")
                    if ev.usage is None:
                        run.usage_missing = True
                        await queue.put(InferenceError(request_id=request_id, error="upstream_usage_missing"))
                    else:
                        await queue.put(_usage_frame(request_id, ev.usage))
                    return
                elif isinstance(ev, Rejected):
                    run.rejected_status = ev.status
                    breaker.failure(offer.vendor_id, status=ev.status)
                    await asyncio.to_thread(wallet.mark_attempt, request_id, attempt_no, dispatch="final",
                                            result=f"rejected_{ev.status}")
                    await queue.put(InferenceError(request_id=request_id, error="vendor_rejected"))
                    return
                elif isinstance(ev, Failed):
                    run.possible_cost = True
                    breaker.failure(offer.vendor_id)
                    await asyncio.to_thread(wallet.mark_attempt, request_id, attempt_no, dispatch="final",
                                            result=ev.reason)
                    await queue.put(InferenceError(request_id=request_id, error=ev.reason))
                    return
            run.possible_cost = True  # the transport ended without a terminal event
            await queue.put(InferenceError(request_id=request_id, error="vendor_stream_broken"))
        except asyncio.CancelledError:
            run.possible_cost = True  # cancelled after the call may have reached the vendor
            raise
        except Exception as exc:  # never let a transport bug leave the request without an outcome
            run.possible_cost = True
            logger.error(f"[{request_id[:8]}] vendor {offer.vendor_id} attempt failed: {type(exc).__name__}")
            await queue.put(InferenceError(request_id=request_id, error="vendor_transport_error"))

    run.task = asyncio.ensure_future(go())
    return queue, run
