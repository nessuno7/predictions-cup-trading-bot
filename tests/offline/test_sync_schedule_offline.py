"""REST sync schedule (TICKET-044): interval, urgent resync, soft-request cap, recheck."""
import asyncio
import time

from inventory import InventoryManager
from test_inventory_offline import FakeSM


def rig(interval=0.6, event_gap=0.25, recheck=0.05):
    sm = FakeSM()
    calls = []
    real = sm.get_positions

    def counted(slug=None):
        calls.append(time.monotonic())
        return real(slug)
    sm.get_positions = counted
    inv = InventoryManager(sm, state_path=None, sync_interval=interval)
    inv.event_gap, inv.discrepancy_recheck = event_gap, recheck
    return inv, sm, calls


async def run_for(inv, seconds, during=None):
    task = asyncio.create_task(inv.run(min_gap=0.01))
    try:
        if during:
            await during()
        else:
            await asyncio.sleep(seconds)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_idle_syncs_only_on_the_interval():
    inv, sm, calls = rig(interval=0.3)
    await run_for(inv, 1.0)
    assert 3 <= len(calls) <= 5                     # start + every 0.3 s
    assert set(inv.sync_reasons) <= {"start", "interval"}


async def test_a_flood_of_soft_requests_is_capped_by_event_gap():
    inv, sm, calls = rig(interval=10.0, event_gap=0.25)

    async def flood():
        await asyncio.sleep(0.05)
        end, n = time.monotonic() + 0.8, 0
        while time.monotonic() < end:                # e.g. fills for unknown orders
            inv.request_sync()
            n += 1
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        return n
    await run_for(inv, 0, during=flood)
    # ~0.9 s with a 0.25 s gap: start + 3-4, never one per request
    assert 3 <= len(calls) <= 5
    # timestamps are taken in the worker thread, and on Windows asyncio timers fire up to
    # ~16 ms early: allow slack, still far above the 5 ms request spacing
    assert all(b - a >= 0.2 for a, b in zip(calls, calls[1:]))


async def test_resync_is_urgent():
    inv, sm, calls = rig(interval=10.0, event_gap=10.0)

    async def go():
        await asyncio.sleep(0.1)
        t = time.monotonic()
        inv.request_sync(urgent=True, reason="resync")
        await asyncio.sleep(0.15)
        assert len(calls) == 2 and calls[1] - t < 0.1
    await run_for(inv, 0, during=go)
    assert inv.sync_reasons.get("resync") == 1


async def test_a_discrepancy_is_rechecked_once_then_back_to_the_interval():
    inv, sm, calls = rig(interval=10.0, recheck=0.05)
    sm.positions = {"data": [{"exchangeId": "7", "quantity": 5}]}   # local has nothing
    inv._pos = {}

    async def go():
        await asyncio.sleep(0.05)
        inv._pos["9"] = {"yes": 3.0, "no": 0.0}      # second sync disagrees again
        await asyncio.sleep(0.3)
    await run_for(inv, 0, during=go)
    assert len(calls) == 2                           # start, recheck; then the 10 s interval
    assert inv.sync_reasons.get("discrepancy") == 1
    assert inv.discrepant_syncs == 2                 # persisted across two syncs
