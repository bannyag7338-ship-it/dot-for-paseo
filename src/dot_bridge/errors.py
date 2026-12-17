"""Bridge domain errors mapped cleanly to HTTP and JSON-RPC status codes."""

from __future__ import annotations


class BridgeError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        *,
        rpc_code: int = -32602,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.rpc_code = rpc_code
