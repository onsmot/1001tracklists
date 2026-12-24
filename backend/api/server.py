"""Factory constructing a bound ``ThreadingHTTPServer`` for SetCast."""

from __future__ import annotations

from http.server import ThreadingHTTPServer

from .routes import SetCastHandler
from .state import SetCastServerState


def create_http_server(
    host: str, port: int, state: SetCastServerState
) -> ThreadingHTTPServer:
    """Create a multi-threaded stdlib HTTP server bound to *state*.

    Args:
        host: Bind address (e.g. ``"0.0.0.0"`` or ``"127.0.0.1"``).
        port: TCP port to listen on (``0`` picks an ephemeral port in tests).
        state: Shared :class:`SetCastServerState` container.

    Returns:
        Ready-to-serve :class:`~http.server.ThreadingHTTPServer` instance.
    """
    handler_cls = type(
        "BoundSetCastHandler",
        (SetCastHandler,),
        {"state": state, "dist_root": state.dist_dir.resolve()},
    )
    return ThreadingHTTPServer((host, port), handler_cls)
