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


class Unauthenticated(DomainError):  # noqa: N818
    """No usable credentials. ``invalid_token``: some were sent, but they're wrong.

    Raised by the API's auth dependency, never inside an idempotent operation,
    so a 401 is never stored as a replayable response.
    """

    code = "unauthenticated"

    def __init__(self, message: str, *, invalid_token: bool) -> None:
        super().__init__(message)
        self.invalid_token = invalid_token


class RateLimited(DomainError):  # noqa: N818
    """The merchant's request budget is used up; retry after ``retry_after_s``.

    Like ``Unauthenticated``, raised by an API dependency before the handler,
    so a 429 never claims an idempotency key and is never stored for replay.
    """

    code = "rate_limited"

    def __init__(self, message: str, *, retry_after_s: int) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s
