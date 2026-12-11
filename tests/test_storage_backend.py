"""Which storage backend the host picks, and that it never picks silently.

A hosted container's local disk is ephemeral, so asking for a backend and
quietly getting local is the worst outcome: audio is written, the request
succeeds, and the next deploy erases it.
"""

import os
import tempfile
import unittest
from unittest import mock

from host.host import Host
from host.pluginhost import PluginError
from tests.test_pluginhost import write_plugin
from tests.test_app import READER_BODY, SPEECH_BODY, STORAGE_BODY

OFF_BODY = STORAGE_BODY + "\n    configured = False\n"


class StorageBackend(unittest.TestCase):
    def setUp(self):
        root = os.path.join(tempfile.mkdtemp(), "plugins")
        write_plugin(root, "reader", "fake", order=10, body=READER_BODY)
        write_plugin(root, "speech", "fake", body=SPEECH_BODY)
        write_plugin(root, "storage", "local", body=STORAGE_BODY)
        write_plugin(root, "storage", "mem", body=STORAGE_BODY)
        write_plugin(root, "storage", "off", body=OFF_BODY)
        self.host = Host(root)
        env = {k: v for k, v in os.environ.items() if k != "FIRESIDE_STORAGE"}
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_nothing_configured_is_local(self):
        self.assertEqual(self.host.storage_backend(), "local")

    def test_default_boots_even_with_no_storage_plugin_installed(self):
        root = os.path.join(tempfile.mkdtemp(), "plugins")
        write_plugin(root, "reader", "fake", order=10, body=READER_BODY)
        self.assertEqual(Host(root).storage_backend(), "local")

    def test_an_installed_backend_is_used(self):
        self.assertEqual(self.host.storage_backend("mem"), "mem")
        os.environ["FIRESIDE_STORAGE"] = "mem"
        self.assertEqual(self.host.storage_backend(), "mem")

    def test_explicit_argument_beats_the_environment(self):
        os.environ["FIRESIDE_STORAGE"] = "mem"
        self.assertEqual(self.host.storage_backend("local"), "local")

    def test_an_unknown_backend_is_an_error_not_local(self):
        with self.assertRaises(PluginError) as cm:
            self.host.storage_backend("azur")
        self.assertIn("azur", str(cm.exception))
        os.environ["FIRESIDE_STORAGE"] = "azur"
        with self.assertRaises(PluginError):
            self.host.storage_backend()

    def test_an_unconfigured_backend_is_an_error_not_local(self):
        with self.assertRaises(PluginError) as cm:
            self.host.storage_backend("off")
        self.assertIn("not configured", str(cm.exception))
        os.environ["FIRESIDE_STORAGE"] = "off"
        with self.assertRaises(PluginError):
            self.host.storage_backend()


if __name__ == "__main__":
    unittest.main()
