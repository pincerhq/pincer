"""Serve an ``MCPServer`` over streamable HTTP: the one pattern every Pincer server uses.

Build the app once with :func:`streamable_http_app`, add any middleware or routes
to that same object, then serve it with :func:`uvicorn_server`. Each
``MCPServer.streamable_http_app()`` call builds a new app, so middleware added
to one app and a different app being served means the middleware never runs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import uvicorn
    from mcp.server.mcpserver import MCPServer
    from starlette.applications import Starlette


def streamable_http_app(server: MCPServer, *, host: str, path: str) -> Starlette:
    """The server's stateless streamable-HTTP app, with the endpoint at *path*.

    *host* is the bind host: the SDK derives its DNS-rebinding protection from it.
    """
    return server.streamable_http_app(streamable_http_path=path, stateless_http=True, host=host)


def uvicorn_server(app: Starlette, *, host: str, port: int, log_level: str) -> uvicorn.Server:
    """A uvicorn server for *app*; await ``.serve()`` on it to run."""
    import uvicorn

    return uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level=log_level))
