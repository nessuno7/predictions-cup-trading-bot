"""Fakes shared by the offline tests."""
import asyncio
import json
import threading

import websockets


class FakeRealtimeServer:
    """Minimal Supabase-Realtime (Phoenix) server on a random local port.

    Acks every phx_join. `on_join(server, ws, topic, conn_no)` may push messages; `push()`
    sends to the latest connection from any thread."""

    def __init__(self, on_join=None):
        self.on_join = on_join
        self.connections = 0
        self.joins = []
        self.ws = None
        self.loop = None
        self.port = None
        self._ready = threading.Event()
        self._stop = None

    async def _handler(self, ws):
        self.connections += 1
        conn_no = self.connections
        self.ws = ws
        async for raw in ws:
            m = json.loads(raw)
            if m["event"] == "phx_join":
                self.joins.append((conn_no, m["topic"], m["payload"]))
                await ws.send(json.dumps({"topic": m["topic"], "event": "phx_reply",
                                          "ref": m["ref"],
                                          "payload": {"status": "ok", "response": {}}}))
                if self.on_join:
                    await self.on_join(self, ws, m["topic"], conn_no)

    def _run(self):
        async def main():
            self.loop = asyncio.get_running_loop()
            self._stop = asyncio.Event()
            async with websockets.serve(self._handler, "127.0.0.1", 0) as server:
                self.port = server.sockets[0].getsockname()[1]
                self._ready.set()
                await self._stop.wait()
        asyncio.run(main())

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        assert self._ready.wait(5), "fake server did not start"
        return self

    def stop(self):
        if self.loop and self._stop:
            self.loop.call_soon_threadsafe(self._stop.set)

    def push(self, topic, event, payload):
        msg = json.dumps({"topic": f"realtime:{topic}", "event": "broadcast",
                          "payload": {"type": "broadcast", "event": event, "payload": payload}})
        asyncio.run_coroutine_threadsafe(self.ws.send(msg), self.loop).result(5)


def broadcast(topic, event, payload):
    return json.dumps({"topic": topic, "event": "broadcast",
                       "payload": {"type": "broadcast", "event": event, "payload": payload}})


class TokenClient:
    """Stands in for SuperMarket.get_realtime_token, pointing at the fake server."""

    def __init__(self, port):
        self.port = port

    def get_realtime_token(self):
        return {"token": "tok", "expiresAt": "2099-01-01T00:00:00Z",
                "supabaseUrl": f"http://127.0.0.1:{self.port}", "anonKey": "anon",
                "channels": {"user": "user:abc"}}
