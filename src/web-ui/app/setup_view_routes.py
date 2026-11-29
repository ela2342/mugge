"""US-184 "What the setup does": the read-only API.

GET /api/v1/setup-view  ->  setup_view.compute(snapshot) as JSON.

Read-only (AC8): GET only; nothing is written to PipeWire, GM or the store.
The magnitudes (8 channels, 16k taps, 200 frequencies, one evaluation per
distinct file) run in a worker thread so the event loop stays free.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request

from . import setup_view

router = APIRouter(prefix="/api/v1/setup-view", tags=["setup-view"])


@router.get("")
async def get_setup_view(request: Request):
    cdsp = getattr(request.app.state, "cdsp", None)
    snap = await setup_view.snapshot(cdsp)
    return await asyncio.to_thread(setup_view.compute, snap)
