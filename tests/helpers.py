import json


class Mcp:
    """Tiny raw Streamable HTTP client used by the security tests."""

    def __init__(self, c, token):
        self.c, self.token, self.sid, self.n = c, token, None, 0

    def headers(self, **extra):
        h = {"Authorization": f"Bearer {self.token}", "Accept": "application/json, text/event-stream",
             "MCP-Protocol-Version": "2025-06-18"}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        return h | extra

    async def rpc(self, method, params=None, **hdr):
        self.n += 1
        return await self.c.post("/mcp", json={"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}},
                                 headers=self.headers(**hdr))

    async def init(self):
        r = await self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        assert r.status_code == 200, r.text
        self.sid = r.headers["mcp-session-id"]
        return r.json()

    async def tool(self, name, **args):
        r = await self.rpc("tools/call", {"name": name, "arguments": args})
        assert r.status_code == 200, r.text
        res = r.json()["result"]
        txt = res["content"][0]["text"]
        return (txt if res["isError"] else json.loads(txt)), res["isError"]
