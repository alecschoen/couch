"""A pretend Kodi JSON-RPC server on a local TCP port, like Kodi's own on 9090."""

import asyncio
import json


class FakeKodi:
    def __init__(self, players=(1,)) -> None:
        self.players = list(players)
        self.paused: list[int] = []
        self.calls: list[str] = []
        self.chatty = True  # send a notification before each reply, as Kodi does
        self.port = 0
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        for writer in list(self._writers):
            writer.close()
        self._server.close()
        await self._server.wait_closed()

    def listeners(self) -> int:
        return len(self._writers)

    async def notify(self, method: str) -> None:
        """Send a notification to every connected client, as Kodi does."""
        note = json.dumps({"jsonrpc": "2.0", "method": method, "params": {"data": None}})
        for writer in list(self._writers):
            writer.write(note.encode())
            await writer.drain()

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        decoder = json.JSONDecoder()
        buffer = ""
        self._writers.add(writer)
        try:
            while chunk := await reader.read(4096):
                buffer += chunk.decode()
                while buffer.strip():
                    try:
                        request, end = decoder.raw_decode(buffer.lstrip())
                    except json.JSONDecodeError:
                        break
                    buffer = buffer.lstrip()[end:]
                    # In two pieces, so the client has to put the reply back together.
                    data = self._answer(request)
                    writer.write(data[: len(data) // 2])
                    await writer.drain()
                    await asyncio.sleep(0.01)
                    writer.write(data[len(data) // 2 :])
                    await writer.drain()
        except ConnectionError:
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    def _answer(self, request: dict) -> bytes:
        method, params = request["method"], request.get("params", {})
        self.calls.append(method)
        out = b""
        if self.chatty:
            note = {"jsonrpc": "2.0", "method": "GUI.OnScreensaverDeactivated", "params": {}}
            out += json.dumps(note).encode()
        if method == "JSONRPC.Ping":
            reply = {"result": "pong"}
        elif method == "Player.GetActivePlayers":
            reply = {"result": [{"playerid": p, "type": "video"} for p in self.players]}
        elif method == "Player.PlayPause" and params.get("play") is False:
            self.paused.append(params["playerid"])
            reply = {"result": {"speed": 0}}
        else:
            reply = {"error": {"code": -32601, "message": "Method not found."}}
        reply.update(jsonrpc="2.0", id=request["id"])
        return out + json.dumps(reply).encode()
