"""Tests for core.retry: what gets retried, how long it waits, when it gives up."""

import unittest

from core.retry import RetryableError, retry


class Flaky:
    """Fails with the given exceptions in turn, then returns 'done'."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "done"


class RetryTests(unittest.TestCase):

    def setUp(self):
        self.waits = []

    def run_retry(self, fn, **kwargs):
        return retry(fn, sleep=self.waits.append, **kwargs)

    def test_success_needs_no_wait(self):
        self.assertEqual(self.run_retry(Flaky()), "done")
        self.assertEqual(self.waits, [])

    def test_backs_off_exponentially(self):
        fn = Flaky(RetryableError("x"), RetryableError("x"), RetryableError("x"))
        self.assertEqual(self.run_retry(fn), "done")
        self.assertEqual(self.waits, [1.0, 2.0, 4.0])

    def test_server_hint_wins_over_schedule(self):
        fn = Flaky(RetryableError("throttled", wait_seconds=3.5))
        self.run_retry(fn)
        self.assertEqual(self.waits, [3.5])

    def test_wait_is_capped(self):
        fn = Flaky(RetryableError("x", wait_seconds=600))
        self.run_retry(fn, max_delay=60)
        self.assertEqual(self.waits, [60])

    def test_gives_up_after_the_last_attempt(self):
        fn = Flaky(*[RetryableError(f"try {i}") for i in range(5)])
        with self.assertRaisesRegex(RetryableError, "try 4"):
            self.run_retry(fn, attempts=5)
        self.assertEqual(fn.calls, 5)
        self.assertEqual(len(self.waits), 4)

    def test_other_errors_are_not_retried(self):
        fn = Flaky(PermissionError("bad token"))
        with self.assertRaises(PermissionError):
            self.run_retry(fn)
        self.assertEqual((fn.calls, self.waits), (1, []))


if __name__ == "__main__":
    unittest.main()
