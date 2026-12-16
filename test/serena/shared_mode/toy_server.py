"""
A shared server with a few simple tools, to be run as a script: ``toy_server.py <socket_path> [idle_timeout [freeze_timeout]]``.
The file ``<socket_path>.calls`` grows by one byte with every call of `echo` and `slow` that has started.
"""

import re
import sys
import time

from mcp.server.mcpserver import MCPServer

from serena.shared_mode.server import SharedServer

toy = MCPServer("toy")


def _record_call() -> None:
    with open(sys.argv[1] + ".calls", "ab") as calls_file:
        calls_file.write(b"x")


@toy.tool()
def echo(text: str) -> str:
    _record_call()
    return text


@toy.tool()
def slow(seconds: float) -> str:
    _record_call()
    time.sleep(seconds)
    return "done"


@toy.tool()
def freeze() -> str:
    # matching takes practically forever, during which no other thread of the process can run
    return str(re.search(r"(a+)+$", "a" * 60 + "b"))


@toy.tool()
def unencodable() -> str:
    return "\ud800"


if __name__ == "__main__":
    timeouts = [float(arg) for arg in sys.argv[2:]]
    SharedServer(toy, sys.argv[1], *timeouts).run()
