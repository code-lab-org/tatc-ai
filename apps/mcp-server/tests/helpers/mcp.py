import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar

from fastmcp import Client

from src import server


class _McpSession:
    """Lazy per-test FastMCP client session backed by one asyncio.Runner."""

    def __init__(self, mcp_server):
        self.mcp_server = mcp_server
        self._runner = None
        self._client = None

    def _ensure_open(self):
        if self._client is not None:
            return
        runner = asyncio.Runner()
        client = Client(self.mcp_server)
        try:
            runner.run(client.__aenter__())
        except BaseException:
            runner.close()
            raise
        self._runner = runner
        self._client = client

    def call_tool(self, name, arguments):
        self._ensure_open()
        return self._runner.run(
            self._client.call_tool(name, arguments, raise_on_error=False)
        )

    def close(self):
        try:
            if self._client is not None and self._runner is not None:
                self._runner.run(self._client.__aexit__(None, None, None))
        finally:
            if self._runner is not None:
                self._runner.close()
            self._client = None
            self._runner = None


_ACTIVE_SESSION: ContextVar[_McpSession | None] = ContextVar(
    "test_mcp_session", default=None
)


@contextmanager
def mcp_session(mcp_server=None):
    """Reuse one in-memory FastMCP client across calls within a single test."""
    session = _McpSession(server.mcp if mcp_server is None else mcp_server)
    token = _ACTIVE_SESSION.set(session)
    try:
        yield
    finally:
        _ACTIVE_SESSION.reset(token)
        session.close()


def call_tool(name, arguments, *, mcp_server=None):
    target = server.mcp if mcp_server is None else mcp_server
    session = _ACTIVE_SESSION.get()
    if session is not None and session.mcp_server is target:
        return session.call_tool(name, arguments)

    async def run():
        async with Client(target) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    return asyncio.run(run())


def call_json_tool(name, arguments):
    result = call_tool(name, arguments)
    text = "\n".join(getattr(part, "text", "") for part in result.content)
    payload = None
    if not result.is_error:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    return result.is_error, text, payload


def begin_access(satellites, start, end):
    error, text, draft = call_json_tool(
        "begin_access_run",
        {"satellite_identifier": satellites, "start_time": start, "end_time": end},
    )
    assert not error, text
    return draft


def set_access_bounds(draft_id, bounds):
    west, south, east, north = bounds
    error, text, draft = call_json_tool(
        "set_access_region",
        {
            "draft_id": draft_id,
            "west_lon": west,
            "south_lat": south,
            "east_lon": east,
            "north_lat": north,
        },
    )
    assert not error, text
    return draft
