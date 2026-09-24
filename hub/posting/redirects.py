"""Redirects that survive the message they carry.

Every page that reports a result does it by redirecting with the text in the
query string, and that text is built from user input: a filename, an author
name, a validation message. Interpolated raw, a ``#`` truncates the message at
the fragment and an ``&`` injects a second parameter -- so the operator gets a
mangled message at the moment they most need a clear one.

``app.security.login_redirect_response`` already encodes its one parameter;
this is the same thing for the rest of them.
"""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import status
from fastapi.responses import RedirectResponse


def see_other(path: str, **params: object) -> RedirectResponse:
    """A 303 to ``path`` carrying ``params``, encoded.

    Parameters that are None are dropped, so a caller can pass an optional
    message without branching on it.
    """
    query = urlencode(
        {key: str(value) for key, value in params.items() if value is not None}
    )
    return RedirectResponse(
        f"{path}?{query}" if query else path,
        status_code=status.HTTP_303_SEE_OTHER,
    )
