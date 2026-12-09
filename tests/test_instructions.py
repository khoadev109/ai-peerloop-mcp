"""The first ~250 characters of the server instructions are all some clients (Codex) show the model.

They must route a bare "peerloop review" to the peerloop skill.
Run:  uv run python -m unittest discover -s tests -v
"""

from __future__ import annotations

import unittest

import support  # noqa: F401  (sets the environment: it must come before the server is imported)

from peerloop_mcp import server  # noqa: E402


class InstructionsTest(unittest.TestCase):
    def test_first_250_characters_route_the_word_peerloop_to_the_skill(self) -> None:
        head = server.mcp.instructions[:250]
        self.assertIn("contains the word peerloop", head)
        self.assertIn('"peerloop review"', head)
        self.assertIn("first load the peerloop skill", head)
        self.assertIn("get_skill", head)


if __name__ == "__main__":
    unittest.main()
