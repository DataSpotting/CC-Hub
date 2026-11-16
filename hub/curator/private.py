"""Email items are the operator's private mail: never drafted, never posted.

One message and one check, used at every door a post could come through (the
Draft buttons, the drafting code, approving, and the hand-off itself), because
today any article can be drafted and a summary would copy paywalled text.
"""

from __future__ import annotations

MESSAGE = "Email items are private: they are never drafted or posted."


class PrivateArticle(ValueError):
    pass


def refuse(article) -> None:
    """Raise ``PrivateArticle`` if ``article`` came from the operator's mailbox."""
    if article is not None and article.is_email:
        raise PrivateArticle(MESSAGE)
