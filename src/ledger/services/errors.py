"""Business errors raised by the service layer.

Services know nothing about HTTP, so these carry only a stable machine-readable
``code`` and a human message. The API layer (``ledger.api.errors``) decides
which HTTP status each one becomes. Clients should branch on ``code``, never
on ``message``.
"""


class DomainError(Exception):
    """Base class: an expected, explainable failure (not a bug)."""

    code: str = "domain_error"

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class NotFound(DomainError):  # noqa: N818  (domain names, not "...Error")
    """The resource doesn't exist, or belongs to another merchant (we don't say which)."""

    code = "not_found"


class Conflict(DomainError):  # noqa: N818
    """The request is valid but clashes with the resource's current state."""

    code = "conflict"


class Unprocessable(DomainError):  # noqa: N818
    """The request is well-formed but its values can't be accepted."""

    code = "unprocessable"
