"""Finding local model servers: which are running, which are only installed, their models."""

import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import requests

from wikt2anki.chat import local

LM_STUDIO = local.SERVERS[1]


def reply(data):
    return Mock(json=lambda: data, raise_for_status=lambda: None)


class FakeServers:
    """Stands in for requests.get: `pages` maps URL -> JSON; anything else is refused."""

    def __init__(self, pages):
        self.pages = pages

    def __call__(self, url, timeout=None):
        if url not in self.pages:
            raise requests.ConnectionError(url)
        return reply(self.pages[url])


class ListModelsTests(unittest.TestCase):

    def test_lm_studio_skips_embeddings_and_lists_loaded_first(self):
        pages = {"http://localhost:1234/v1/models": {"data": [{"id": "x"}]},
                 "http://localhost:1234/api/v0/models": {"data": [
                     {"id": "nomic-embed", "type": "embeddings", "state": "not-loaded"},
                     {"id": "qwen3.5-9b", "type": "llm", "state": "not-loaded"},
                     {"id": "gemma-4-e4b", "type": "vlm", "state": "loaded"}]}}
        with patch.object(local.requests, "get", FakeServers(pages)):
            self.assertEqual(local.list_models(LM_STUDIO.url),
                             [("gemma-4-e4b", True), ("qwen3.5-9b", False)])

    def test_ollama_marks_models_in_memory_as_loaded(self):
        pages = {"http://localhost:11434/v1/models": {"data": [
                     {"id": "gemma4:e4b"}, {"id": "qwen3.6:latest"}, {"id": "nomic-embed-text"}]},
                 "http://localhost:11434/api/ps": {"models": [
                     {"name": "qwen3.6:latest", "model": "qwen3.6:latest"}]}}
        with patch.object(local.requests, "get", FakeServers(pages)):
            self.assertEqual(local.list_models(local.OLLAMA.url),
                             [("qwen3.6:latest", True), ("gemma4:e4b", False)])

    def test_other_servers_and_lookalikes(self):
        # A server that answers every /models path with the OpenAI list isn't taken for LM Studio.
        pages = {"http://localhost:8080/v1/models": {"data": [{"id": "m"}]},
                 "http://localhost:8080/api/v0/models": {"data": [{"id": "m"}]}}
        with patch.object(local.requests, "get", FakeServers(pages)):
            self.assertEqual(local.list_models("http://localhost:8080/v1"), [("m", False)])
            with self.assertRaises(requests.ConnectionError):
                local.list_models("http://localhost:9999/v1")


class DiscoverTests(unittest.TestCase):

    def discover(self, pages, installed=(), urls=()):
        installed_check = lambda server: server.name in installed  # noqa: E731
        with patch.object(local.requests, "get", FakeServers(pages)), \
                patch.object(local.Server, "installed", installed_check):
            return local.discover(urls)

    def test_bad_model_ids_do_not_break_discovery(self):
        for bad in (None, 123, "", [], {}):
            with self.subTest(bad=bad):
                found = self.discover({LM_STUDIO.url + "/models": {"data": [{"id": bad}, {"id": "chat"}]}})
                self.assertEqual(local.pick(found), (LM_STUDIO.url, "chat"))

    def test_running_and_installed_servers(self):
        found = self.discover({"http://localhost:11434/v1/models": {"data": [{"id": "gemma"}]}},
                              installed={"LM Studio"})
        self.assertEqual([(f.server.name, f.models) for f in found],
                         [("Ollama", [("gemma", False)]), ("LM Studio", None)])
        self.assertTrue(found[0].running)
        self.assertFalse(found[1].running)
        self.assertEqual(local.pick(found), (local.OLLAMA.url, "gemma"))
        self.assertIsNone(local.pick(found, "other"))

    def test_base_url_is_listed_first_even_when_down(self):
        found = self.discover({}, urls=["http://localhost:9999/v1"])
        self.assertEqual([(f.server.name, f.running) for f in found], [("Custom", False)])
        # A --base-url that's a known server's address is that server.
        found = self.discover({}, urls=[LM_STUDIO.url + "/"])
        self.assertEqual([f.server.name for f in found], ["LM Studio"])

    def test_pick_finds_the_server_with_the_model(self):
        found = [local.Found(local.OLLAMA, [("gemma4:e4b", False), ("qwen3.6:latest", False)]),
                 local.Found(LM_STUDIO, [("qwen/qwen3.5-9b", True)])]
        self.assertEqual(local.pick(found, "qwen/qwen3.5-9b"), (LM_STUDIO.url, "qwen/qwen3.5-9b"))
        self.assertEqual(local.pick(found, "qwen3.6"), (local.OLLAMA.url, "qwen3.6"))

    def test_not_running_messages(self):
        self.assertIn("No local model server found", local.not_running([]))
        message = local.not_running([local.Found(LM_STUDIO)])
        self.assertIn("LM Studio (localhost:1234): open LM Studio and start its server", message)
        self.assertIn("Ollama has no models", local.not_running([local.Found(local.OLLAMA, [])]))

    def test_installed_checks_commands_and_paths(self):
        server = local.Server("X", "http://localhost:1/v1", "start it", ("x-server",), ("~/.x",))
        with patch("shutil.which", return_value=None), patch("glob.glob", return_value=[]):
            self.assertFalse(server.installed())
        with patch("shutil.which", return_value="/usr/bin/x-server"):
            self.assertTrue(server.installed())
        with patch("shutil.which", return_value=None), patch("glob.glob", return_value=["~/.x"]):
            self.assertTrue(server.installed())


class MessageTests(unittest.TestCase):

    def test_server_down_hints(self):
        self.assertIn("Ollama: run: ollama serve", local.server_down(local.OLLAMA.url + "/"))
        self.assertIn("LM Studio: open LM Studio", local.server_down(LM_STUDIO.url))
        self.assertNotIn("(", local.server_down("http://localhost:9999/v1"))

    def test_check_local_model(self):
        client = Mock(base_url=local.OLLAMA.url + "/")
        client.models.list.return_value = [NS(id="qwen3.6:latest"), NS(id="gemma4:e4b")]
        with patch("builtins.print") as printed:
            local.check_local_model(client, "qwen3.6")  # ":latest" may be left out
            local.check_local_model(client, "gemma4:e4b")
            printed.assert_not_called()
            local.check_local_model(client, "llama9")
        self.assertIn("doesn't list 'llama9'", printed.call_args_list[0].args[0])
        self.assertIn("ollama pull llama9", printed.call_args_list[1].args[0])


class UnreachableModelListTests(unittest.TestCase):

    def test_check_local_model_is_quiet_if_the_list_fails(self):
        client = Mock(base_url=local.OLLAMA.url)
        client.models.list.side_effect = RuntimeError("down")
        with patch("builtins.print") as printed:
            local.check_local_model(client, "anything")
        printed.assert_not_called()

    def test_windows_install_folders_use_localappdata(self):
        # The Windows paths come from %LOCALAPPDATA%, which every Windows user has.
        names = [s.name for s in local.SERVERS if any(local.LOCALAPPDATA in p for p in s.paths)]
        self.assertEqual(names, ["Ollama", "LM Studio", "Jan", "GPT4All"])


if __name__ == "__main__":
    unittest.main()
