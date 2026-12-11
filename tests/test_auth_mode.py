"""Whether the server demands a session, decided from flags and environment.

--open exists for a developer on a laptop. It must never be able to switch auth
off on a box that said it is hosted or asked for auth by name: an env var left
over in a container image is not a reason to serve every account to the world.
"""

import unittest

from host.app import resolve_require_auth


def mode(hosted=False, require=False, open_=False, env=None):
    return resolve_require_auth(hosted, require, open_, env or {})


class RequireAuth(unittest.TestCase):
    def test_default_requires_a_session(self):
        self.assertEqual(mode(), (True, None))

    def test_open_alone_turns_auth_off(self):
        self.assertEqual(mode(open_=True), (False, None))
        self.assertEqual(mode(env={"FIRESIDE_OPEN": "1"}), (False, None))

    def test_require_auth_alone(self):
        self.assertEqual(mode(require=True), (True, None))
        self.assertEqual(mode(env={"FIRESIDE_REQUIRE_AUTH": "1"}), (True, None))

    def test_hosted_beats_open_env_with_a_warning(self):
        require, warn = mode(hosted=True, env={"FIRESIDE_OPEN": "1"})
        self.assertTrue(require)
        self.assertIn("FIRESIDE_OPEN", warn)
        self.assertIn("hosted", warn)

    def test_hosted_beats_open_flag_with_a_warning(self):
        require, warn = mode(hosted=True, open_=True)
        self.assertTrue(require)
        self.assertTrue(warn)

    def test_require_auth_beats_open_env_with_a_warning(self):
        require, warn = mode(env={"FIRESIDE_REQUIRE_AUTH": "1", "FIRESIDE_OPEN": "1"})
        self.assertTrue(require)
        self.assertIn("require", warn.lower())

    def test_require_auth_flag_beats_open_env(self):
        require, warn = mode(require=True, env={"FIRESIDE_OPEN": "1"})
        self.assertTrue(require)
        self.assertTrue(warn)

    def test_hosted_with_no_open_says_nothing(self):
        self.assertEqual(mode(hosted=True), (True, None))

    def test_junk_env_values_are_not_set(self):
        self.assertEqual(mode(env={"FIRESIDE_OPEN": "0"}), (True, None))
        self.assertEqual(mode(hosted=True, env={"FIRESIDE_OPEN": "no"}), (True, None))


if __name__ == "__main__":
    unittest.main()
