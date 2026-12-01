import sqlite3
import tempfile
import unittest
from pathlib import Path

from local_qwen.accounts import Accounts


class AccountsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "manager"
        self.accounts = Accounts(self.root)

    def test_token_lifecycle_preserves_workspace(self):
        token = self.accounts.issue("小林")
        person = self.accounts.lookup(token)
        self.accounts.workspace(person).remember("色", "蓝")
        self.assertNotIn(token.encode(), self.accounts.path.read_bytes())
        with self.assertRaises(ValueError):
            self.accounts.issue("小林")
        self.assertTrue(self.accounts.revoke("小林"))
        self.assertIsNone(self.accounts.lookup(token))
        self.assertFalse(self.accounts.revoke("小林"))
        restored = Accounts(self.root)
        new = restored.issue("小林", rotate=True)
        self.assertEqual(person, restored.lookup(new))
        self.assertIsNone(restored.lookup(token))
        self.assertEqual(restored.workspace(person).memories()[0]["value"], "蓝")
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)

    def test_identity_boundaries(self):
        alice, bob = [self.accounts.workspace(self.accounts.lookup(self.accounts.issue(name)))
                      for name in ("alice", "bob")]
        session = alice.create_session("l1")
        alice.append_turn(session, "secret", "answer")
        alice.remember("private", "yes")
        self.assertIsNone(bob.session(session))
        self.assertEqual(bob.memories(), [])
        self.assertEqual(bob.history(session), [])
        self.assertIsNone(self.accounts.lookup(""))
        with self.assertRaises(ValueError):
            self.accounts.issue("../admin")
        with self.assertRaises(ValueError):
            self.accounts.issue("new", rotate=True)
