"""What every component gets: the config and the store."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable
from dataclasses import dataclass

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .config import Config
from .errors import DebugError
from .store import Store


@dataclass
class Context:
    config: Config
    store: Store


def add_tool(mcp: MCPServer, fn: Callable[..., str], read_only: bool) -> None:
    """Register a blocking function as a text-only tool, off the event loop, with clean errors."""

    @functools.wraps(fn)
    async def call(*args, **kwargs) -> str:
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except DebugError as e:
            raise ToolError(str(e)) from None

    annotations = ToolAnnotations(read_only_hint=True, open_world_hint=False) if read_only else None
    # structured_output=False: otherwise every result is sent twice
    mcp.tool(annotations=annotations, structured_output=False)(call)
