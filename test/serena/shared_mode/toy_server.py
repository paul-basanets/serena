"""
A shared server with a few simple tools, to be run as a script: ``toy_server.py <socket_path> [idle_timeout]``.
"""

import os
import sys
import time

from mcp.server.mcpserver import MCPServer

from serena.shared_mode.server import SharedServer

toy = MCPServer("toy")


@toy.tool()
def pid() -> int:
    return os.getpid()


@toy.tool()
def echo(text: str) -> str:
    return text


@toy.tool()
def slow(seconds: float) -> str:
    time.sleep(seconds)
    return "done"


@toy.tool()
def die() -> str:
    os._exit(1)


if __name__ == "__main__":
    idle_timeout = float(sys.argv[2]) if len(sys.argv) > 2 else SharedServer.IDLE_TIMEOUT_SECONDS
    SharedServer(toy, sys.argv[1], idle_timeout).run()
