import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import collect
import privacy


def env(debug, actions):
    return mock.patch.dict(os.environ, {"DEBUG_MODE": debug, "GITHUB_ACTIONS": actions})


class PrivacyTest(unittest.TestCase):
    def test_show_private(self):
        for debug, actions, want in [("", "", False), ("true", "", True),
                                     ("", "true", False), ("true", "true", False)]:
            with self.subTest(debug=debug, actions=actions), env(debug, actions):
                self.assertEqual(privacy.show_private(), want)

    def _collect_log(self):
        item = {"ts": 1, "date": "2026-11-29", "text": "秘密のメモ"}
        buf = io.StringIO()
        with mock.patch.object(collect.gist_store, "load_state",
                               return_value={"offset": 0, "messages": []}), \
             mock.patch.object(collect, "fetch_updates", return_value=[]), \
             mock.patch.object(collect, "extract_messages", return_value=[item]), \
             redirect_stdout(buf):
            collect.collect_once("t", "c", "g", "k", dry_run=True)
        return buf.getvalue()

    def test_collect_preview(self):
        with env("true", "true"):
            self.assertNotIn("秘密のメモ", self._collect_log())
        with env("true", ""):
            self.assertIn("秘密のメモ", self._collect_log())


if __name__ == "__main__":
    unittest.main()
