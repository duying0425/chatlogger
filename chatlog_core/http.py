"""Blocking HTTP helpers over the standard library only."""

from __future__ import annotations

import json
import urllib.request

DEFAULT_MAX_BYTES = 64 * 1024
"""Reply size cap of the key-check endpoint; project sync allows more."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would resend the Authorization header to the new address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001 - urllib signature
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http_post_json(
    url: str, secret: str, body: dict, timeout: float, *, max_bytes: int = DEFAULT_MAX_BYTES
) -> dict:
    """POST ``body`` as JSON with the service secret; return the decoded reply.

    Raises on network errors, timeouts, redirects and non-2xx statuses (``urllib`` does),
    and when the reply is larger than ``max_bytes``. The secret never follows a redirect.
    """
    raw = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=raw,
        method="POST",
        headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
    )
    with _opener.open(request, timeout=timeout) as response:  # noqa: S310 - configured URL
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("reply too large")
    return json.loads(data)
