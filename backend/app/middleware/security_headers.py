from starlette.middleware.base import BaseHTTPMiddleware
from fastapi import Request

from app.config import settings

_CSP = "; ".join(
    [
        "default-src 'self'",
        # 'unsafe-eval' is required because the Nextflow HTML report embeds
        # Plotly, which JITs vector math via `new Function(...)`. The report
        # renders in a srcdoc iframe whose CSP is inherited from this page
        # per the HTML spec (sandbox doesn't change that), so without
        # unsafe-eval the report's plots and task table stay blank.
        "script-src 'self' 'unsafe-inline' 'unsafe-eval'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'self'",
        "form-action 'self'",
    ]
)


# The global policy plus the CSP ``sandbox`` directive, for a response whose body is an untrusted
# HTML document (the Nextflow or Custom Pipeline run report). A document opened from such a
# response gets an opaque origin and cannot run scripts, so it can never act with the application's
# origin. The run page fetches the report as text and renders it in its own sandboxed iframe; a
# fetch ignores this header. A route sets exactly this value; anything else is replaced below, so no
# route can relax the global policy.
SANDBOXED_DOCUMENT_CSP = _CSP + "; sandbox"


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)

        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        sandboxed = response.headers.get("Content-Security-Policy") == SANDBOXED_DOCUMENT_CSP
        response.headers["Content-Security-Policy"] = SANDBOXED_DOCUMENT_CSP if sandboxed else _CSP

        if settings.ssl_enabled:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        return response
