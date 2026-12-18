import os
import signal
import sys
import unittest
from unittest.mock import patch

import run


class BootstrapSafetyTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX signal inheritance")
    def test_child_can_handle_sigint_and_parent_restores_handler(self):
        original = signal.getsignal(signal.SIGINT)
        self.addCleanup(signal.signal, signal.SIGINT, original)
        script = """
import signal
try:
    signal.raise_signal(signal.SIGINT)
except KeyboardInterrupt:
    raise SystemExit(130)
raise SystemExit(7)
"""
        with patch.object(run, "venv_works", return_value=True), \
                patch.object(run, "install_requirements"), patch.object(run, "VENV_PYTHON", sys.executable), \
                patch.object(sys, "argv", ["run.py", "-c", script]):
            self.assertEqual(run.main(), 130)
        self.assertIs(signal.getsignal(signal.SIGINT), original)
