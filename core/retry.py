"""Retry with exponential backoff, for errors that may go away on their own.

A connector decides which errors are worth retrying (a rate limit, a 5xx, a
dropped connection) and raises RetryableError for those. Everything else
(bad credentials, a malformed query, an order over the line-item limit) is
raised as-is and is never retried, because trying again gives the same answer.
"""

import time
from typing import Callable, TypeVar

T = TypeVar("T")

MAX_ATTEMPTS = 5      # 1 try + 4 retries
BASE_DELAY = 1.0      # seconds before the first retry; doubles each time: 1, 2, 4, 8
MAX_DELAY = 60.0      # never wait longer than this between two tries


class RetryableError(Exception):
    """An error worth trying again.

    wait_seconds is the server's own hint (Retry-After, or Shopify's throttle
    status), when it gives one; otherwise the backoff schedule decides.
    """

    def __init__(self, message: str, wait_seconds: float | None = None) -> None:
        super().__init__(message)
        self.wait_seconds = wait_seconds


def retry(fn: Callable[[], T], *,
          attempts: int = MAX_ATTEMPTS,
          base_delay: float = BASE_DELAY,
          max_delay: float = MAX_DELAY,
          sleep: Callable[[float], None] = time.sleep) -> T:
    """Call fn(); on RetryableError wait and call it again, up to `attempts` times in all.

    Any other exception propagates at once. After the last attempt the
    RetryableError itself propagates, so the caller sees why it gave up.
    """
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except RetryableError as exc:
            if attempt == attempts:
                raise
            if exc.wait_seconds is not None:
                delay = exc.wait_seconds
            else:
                delay = base_delay * 2 ** (attempt - 1)
            sleep(min(max(delay, 0.0), max_delay))
    raise AssertionError("unreachable")  # pragma: no cover
