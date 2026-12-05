from fastapi import HTTPException, status


class RateLimitExceededError(HTTPException):
    """
    Raised when a client exceeds their rate limit.
    Returns 429 with Retry-After header so clients know
    when to retry — protecting both legitimate users who
    hit the limit accidentally and blocking malicious ones.
    """

    def __init__(self, retry_after: int = 60):
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded — please retry after the indicated period",
            headers={"Retry-After": str(retry_after)},
        )


class BudgetExceededError(HTTPException):
    """
    Raised when a reservation would take a budget past its limit.
    Retry-After points at the window roll; leases settling earlier may free
    budget sooner.
    """

    def __init__(self, retry_after: int, meter: str = "tokens"):
        super().__init__(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Budget exceeded for {meter} — retry after the indicated period",
            headers={"Retry-After": str(retry_after)},
        )


class UnauthorizedError(HTTPException):
    """Raised when JWT is missing or invalid."""

    def __init__(self, detail: str = "Not authenticated"):
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=detail,
            headers={"WWW-Authenticate": "Bearer"},
        )


class ForbiddenError(HTTPException):
    """Raised when a client is hard-blocked."""

    def __init__(self, detail: str = "Access denied"):
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )


class AbuseDetectedError(HTTPException):
    """
    Raised when behavioral analysis confirms abusive patterns.
    Carries the specific reason so the error handler can include
    it in the response for admin visibility.
    """

    def __init__(self, reason: str = "Abusive behavior detected"):
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=reason,
        )


# ── MCP lane (v2) ─────────────────────────────────────────────────────────────
# MCP clients expect JSON-RPC error objects, not {"detail": ...}, so these are
# not HTTPExceptions; app.main renders them with mcp_error_response().

JSONRPC_INVALID_REQUEST = -32600
JSONRPC_PARSE_ERROR = -32700
JSONRPC_SERVER_ERROR = -32000  # implementation-defined range
MCP_HEADER_MISMATCH = -32020  # SEP-2243 HeaderMismatch (reassigned from -32001)


class McpError(Exception):
    http_status = 400
    rpc_code = JSONRPC_INVALID_REQUEST

    def __init__(
        self,
        message: str,
        *,
        request_id: object = None,
        data: dict[str, object] | None = None,
        retry_after: int | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.request_id = request_id
        self.data = data or {}
        self.retry_after = retry_after


class McpParseError(McpError):
    rpc_code = JSONRPC_PARSE_ERROR


class McpInvalidRequestError(McpError):
    rpc_code = JSONRPC_INVALID_REQUEST


class McpHeaderMismatchError(McpError):
    """Mcp-* headers missing, or different from the JSON-RPC body (400)."""

    rpc_code = MCP_HEADER_MISMATCH


class LoopDetectedError(McpError):
    """The same tool was called with the same arguments too often (429)."""

    http_status = 429
    rpc_code = JSONRPC_SERVER_ERROR


class ToolQuotaExceededError(McpError):
    """A per-tool call quota for this subject is spent for the window (429)."""

    http_status = 429
    rpc_code = JSONRPC_SERVER_ERROR


class McpUpstreamError(McpError):
    """The MCP upstream could not be reached (502)."""

    http_status = 502
    rpc_code = JSONRPC_SERVER_ERROR
