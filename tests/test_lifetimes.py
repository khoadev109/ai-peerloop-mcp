import os
import unittest
from unittest import mock

import support  # noqa: F401  (puts src/ on the path, as in the other tests)
from peerloop_mcp import lifetimes


class LifetimesTests(unittest.TestCase):
    def test_defaults_are_the_documented_ones(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(lifetimes.signin_seconds(), 600)
            self.assertEqual(lifetimes.flow_cookie_seconds(), 3600)
            self.assertEqual(lifetimes.auth_code_seconds(), 300)
            self.assertEqual(lifetimes.access_token_seconds(), 3600)
            self.assertEqual(lifetimes.refresh_token_seconds(), 30 * 86400)
            self.assertEqual(lifetimes.purge_interval_seconds(), 600)

    def test_the_environment_overrides_them(self):
        env = {"PEERLOOP_SIGNIN_TTL_SECONDS": "1800", "PEERLOOP_REFRESH_TOKEN_DAYS": "7", "PEERLOOP_AUTH_CODE_SECONDS": "120"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(lifetimes.signin_seconds(), 1800)
            self.assertEqual(lifetimes.refresh_token_seconds(), 7 * 86400)
            self.assertEqual(lifetimes.auth_code_seconds(), 120)

    def test_a_typo_or_a_too_small_value_keeps_the_default(self):
        for bad in ("abc", "0", "-5", "5"):
            with mock.patch.dict(os.environ, {"PEERLOOP_SIGNIN_TTL_SECONDS": bad}, clear=True):
                self.assertEqual(lifetimes.signin_seconds(), 600, bad)


if __name__ == "__main__":
    unittest.main()
