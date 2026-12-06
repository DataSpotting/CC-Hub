"""``DATABASE_PASSWORD`` put into ``DATABASE_URL``: one rule for all three parts.

Typed into the URL itself, an @ ends the password and a % starts an escape, so a password with
either fails to connect. Kept apart and put in here with SQLAlchemy's own escaping, any
password works. The parts read the same two settings from the one ``.env``; each applies this,
or the curator and metrics would connect without the password posting uses.
"""

from __future__ import annotations

from sqlalchemy.engine import make_url


def with_password(url: str, password: str) -> str:
    """``url`` carrying ``password``; ``url`` as it is when there is none to add."""
    if not password:
        return url
    return make_url(url).set(password=password).render_as_string(hide_password=False)
