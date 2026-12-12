import asyncio
import importlib
import io
import re
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
import ytws_client as client
from ytws_client import console_fit, setup_help


class IsolatedConfigCase(unittest.TestCase):
    """Parses argv against a private config path so a developer's local TOML cannot leak in."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config_path = Path(folder.name) / "test.toml"

    def parse(self, argv, config_text=None):
        if config_text is not None:
            self.config_path.write_text(config_text, encoding="utf-8")
        return client.parse_args(list(argv) + ["--config", str(self.config_path)])


def tokens_in(message):
    return re.findall(r"токен \d+: (\S+)", message)


class FirstRunHintTests(IsolatedConfigCase):
    def message_for(self, argv, config_text=None):
        with self.assertRaises(client.ConfigurationError) as caught:
            client.build_cfg(self.parse(list(argv) + ["--no-log"], config_text))
        return str(caught.exception)

    def assert_has_two_tokens(self, message):
        found = tokens_in(message)
        self.assertEqual(len(found), 2)
        self.assertNotEqual(found[0], found[1])
        for token in found:
            self.assertGreaterEqual(len(token), 8)
            self.assertTrue(token.isalnum())

    def test_no_config_and_no_arguments_points_to_readme_and_shows_tokens(self):
        message = self.message_for([])
        self.assertIn("--worker", message)
        self.assertIn("--token", message)
        self.assertIn("Файл настроек не найден", message)
        self.assertIn(client.README_SECTION, message)
        self.assertIn("README.md", message)
        self.assert_has_two_tokens(message)

    def test_config_without_worker_still_points_to_readme(self):
        message = self.message_for([], config_text='token = "SOMETHING_LONG"\n')
        self.assertIn("--worker", message)
        self.assertNotIn("Файл настроек не найден", message)
        self.assertIn(client.README_SECTION, message)
        self.assert_has_two_tokens(message)

    def test_missing_token_only_shows_tokens(self):
        message = self.message_for(["--worker", "https://example.workers.dev"])
        self.assertIn("--token", message)
        self.assertNotIn("--worker и", message)
        self.assert_has_two_tokens(message)

    def test_empty_worker_in_config_counts_as_missing(self):
        message = self.message_for([], config_text='worker = ""\ntoken = "SOMETHING_LONG"\n')
        self.assertIn("--worker", message)

    def test_configured_run_has_no_hint(self):
        cfg = client.build_cfg(self.parse(["--worker", "https://example.workers.dev", "--token", "TEST_TOKEN", "--no-log"]))
        self.assertEqual(cfg.token, "TEST_TOKEN")

    def test_each_run_generates_new_tokens(self):
        first = tokens_in(self.message_for([]))
        second = tokens_in(self.message_for([]))
        self.assertTrue(set(first).isdisjoint(second))


class AutoDirectRetryConfigTests(IsolatedConfigCase):
    base_args = [
        "--worker", "https://example.workers.dev", "--token", "TEST_TOKEN",
        "--no-log",
    ]

    def build(self, argv=(), config_text=None):
        return client.build_cfg(self.parse(self.base_args + list(argv), config_text))

    def test_auto_direct_retry_is_enabled_by_default(self):
        self.assertTrue(self.build().auto_direct_retry)

    def test_cli_can_disable_auto_direct_retry(self):
        self.assertFalse(self.build(["--no-auto-direct-retry"]).auto_direct_retry)

    def test_toml_can_disable_retry_and_cli_can_override_it(self):
        config_text = 'auto_direct_retry = false\n'
        self.assertFalse(self.build(config_text=config_text).auto_direct_retry)
        self.assertTrue(self.build(["--auto-direct-retry"], config_text).auto_direct_retry)


class TokenGenerationTests(IsolatedConfigCase):
    def test_tokens_are_valid_for_worker_cli_and_url(self):
        for token in client.generate_tokens(count=50):
            with self.subTest(token=token):
                self.assertGreaterEqual(len(token), 32)  # the Worker (MIN_TOKEN_LENGTH) rejects shorter secrets
                self.assertNotEqual(token, "CHANGE_ME_LONG_RANDOM_STRING")
                self.assertTrue(token.isascii() and token.isalnum())
                self.assertFalse(token.startswith("-"))  # argparse would read it as an option

    def test_generated_length_meets_the_worker_minimum(self):
        # Worker and client are separate files: keep the minimum in one place of truth.
        source = (Path(setup_help.project_root()) / "yt-proxy-worker.js").read_text(encoding="utf-8")
        match = re.search(r"const MIN_TOKEN_LENGTH = (\d+);", source)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(setup_help.TOKEN_LENGTH, int(match.group(1)))

    def test_default_count_is_two_and_unique(self):
        tokens = client.generate_tokens()
        self.assertEqual(len(tokens), setup_help.EXAMPLE_TOKEN_COUNT)
        self.assertEqual(len(set(tokens)), len(tokens))

    def test_generated_token_is_accepted_by_the_cli(self):
        token = client.generate_tokens(count=1)[0]
        cfg = client.build_cfg(self.parse(["--worker", "https://example.workers.dev", "--token", token, "--no-log"]))
        self.assertEqual(cfg.token, token)

    def test_readme_contains_the_section_the_hint_points_to(self):
        readme = (Path(setup_help.project_root()) / "README.md").read_text(encoding="utf-8")
        self.assertIn("## " + client.README_SECTION, readme)
        self.assertIn('<a id="cloudflare-worker-setup"></a>', readme)


class LegacyRemovalTests(IsolatedConfigCase):
    def test_removed_cli_options_are_rejected(self):
        for option in (["--domains", "example.com"], ["--no-fallback"]):
            with self.subTest(option=option), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.parse(option)

    def test_compat_modules_and_aliases_are_gone(self):
        for name in ("ytws_client.policy", "ytws_client.websocket"):
            with self.subTest(module=name):
                with self.assertRaises(ModuleNotFoundError):
                    importlib.import_module(name)
        for name in ("LegacyWebSocket", "legacy_mask", "matches", "DOMAINS"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(client, name))

    def test_config_has_no_unused_domains_or_fallback(self):
        cfg = client.build_cfg(self.parse(["--worker", "https://example.workers.dev", "--token", "TEST_TOKEN", "--no-log"]))
        self.assertFalse(hasattr(cfg, "domains"))
        self.assertFalse(hasattr(cfg, "fallback"))

    def test_unused_node_state_is_gone(self):
        self.assertNotIn("last_up", client.new_node_stats())


class KeyLayoutTests(unittest.TestCase):
    def test_cyrillic_letters_map_to_dashboard_keys(self):
        for typed, expected in (("в", "d"), ("В", "d"), ("ц", "w"), ("Ц", "w"),
                                ("ф", "a"), ("Ф", "a"), ("з", "p"), ("З", "p")):
            with self.subTest(typed=typed):
                self.assertEqual(client.normalize_key(typed), expected)

    def test_latin_letters_are_unchanged_and_lowercased(self):
        self.assertEqual(client.normalize_key("D"), "d")
        self.assertEqual(client.normalize_key("w"), "w")

    def feed(self, *chars):
        queue = list(chars)
        return client.read_key(lambda: queue.pop(0))

    def test_read_key_handles_arrows_and_letters(self):
        self.assertEqual(self.feed("\xe0", "H"), "up")
        self.assertEqual(self.feed("\x00", "P"), "down")
        self.assertEqual(self.feed("в"), "d")
        self.assertEqual(self.feed("A"), "a")

    def test_read_key_ignores_unknown_extended_and_empty_keys(self):
        self.assertIsNone(self.feed("\xe0", "K"))
        self.assertIsNone(self.feed(""))

    def test_russian_keys_change_the_route_through_the_dashboard_handler(self):
        class Decisions:
            def __init__(self):
                self.calls = []
            def set(self, host, decision, manual=False):
                self.calls.append((host, decision, manual))
            def set_auto(self, host):
                self.calls.append((host, "auto"))
        cfg = type("Cfg", (), {"dec": Decisions()})()
        # The package namespace exports the dashboard() function under the module's name.
        dashboard = importlib.import_module("ytws_client.dashboard")
        saved = dashboard.DASH_HOSTS[:], dashboard.SELECTED_HOST
        try:
            dashboard.DASH_HOSTS[:] = ["a.googlevideo.com"]
            dashboard.SELECTED_HOST = "a.googlevideo.com"
            asyncio.run(dashboard.handle_dashboard_key(cfg, client.normalize_key("в")))
            asyncio.run(dashboard.handle_dashboard_key(cfg, client.normalize_key("ц")))
            asyncio.run(dashboard.handle_dashboard_key(cfg, client.normalize_key("ф")))
        finally:
            dashboard.DASH_HOSTS[:] = saved[0]
            dashboard.SELECTED_HOST = saved[1]
            client.NODES.pop("a.googlevideo.com", None)
        self.assertEqual(cfg.dec.calls, [("a.googlevideo.com", "direct", True),
                                         ("a.googlevideo.com", "worker", True),
                                         ("a.googlevideo.com", "auto")])


class ConsoleFitTests(unittest.TestCase):
    RED = "\x1b[31m"
    RESET = "\x1b[0m"

    def test_short_line_is_untouched(self):
        self.assertEqual(console_fit.clip_line("abc", 80), "abc")
        self.assertEqual(console_fit.wrap_line("a | b", 80), ["a | b"])

    def test_clip_respects_width_and_closes_colour(self):
        text = self.RED + "x" * 100 + self.RESET
        clipped = console_fit.clip_line(text, 30)
        self.assertEqual(console_fit.visible_len(clipped), 30)
        self.assertTrue(clipped.endswith("…"))
        self.assertIn(self.RESET, clipped)

    def test_clip_unstyled_text_adds_no_escape(self):
        self.assertNotIn("\x1b", console_fit.clip_line("y" * 100, 30))

    def test_wrap_breaks_at_separators_and_keeps_every_segment(self):
        segments = ["SOCKS5 127.0.0.1:1080", "PAC http://127.0.0.1:8089/proxy.pac", "HTTP-мост выкл", "Worker name.workers.dev"]
        pieces = console_fit.wrap_line(" | ".join(segments), 50)
        self.assertGreater(len(pieces), 1)
        for piece in pieces:
            self.assertLessEqual(console_fit.visible_len(piece), 50)
        joined = "\n".join(pieces)
        for segment in segments:
            self.assertIn(segment, joined)

    def test_wrap_carries_colour_to_continuation_lines(self):
        text = "\x1b[1m" + " | ".join(["a" * 20, "b" * 20, "c" * 20]) + self.RESET
        pieces = console_fit.wrap_line(text, 30)
        self.assertGreater(len(pieces), 1)
        for piece in pieces:
            self.assertTrue(piece.startswith("\x1b[1m"))
            self.assertTrue(piece.endswith(self.RESET))
            self.assertLessEqual(console_fit.visible_len(piece), 30)

    def test_oversized_segment_is_clipped(self):
        pieces = console_fit.wrap_line("short | " + "z" * 200, 40)
        for piece in pieces:
            self.assertLessEqual(console_fit.visible_len(piece), 40)

    def test_dashboard_lines_fit_the_console(self):
        cfg = type("Cfg", (), {
            "listen_host": "127.0.0.1", "listen_port": 1080, "pac_port": 8089,
            "http_connect_port": 18080, "w_host": "very-long-worker-name.some-subdomain.workers.dev",
            "worker_state": "OK", "dash_keep": 180, "dec": None, "http_bridge": None,
        })()
        for width in (60, 79, 119):
            with self.subTest(width=width):
                lines = client.render_dashboard(cfg, color=True, width=width)
                for line in lines:
                    self.assertLessEqual(console_fit.visible_len(line), width, line)
                text = "\n".join(console_fit.wrap_line(line, 10**6)[0] for line in lines)
                plain = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
                # Wrapping must not drop figures from the statistics lines.
                for label in ("Узлов в таблице", "Сбоев Worker", "Трафик: прямой", "Ctrl+C"):
                    self.assertIn(label, plain)

    def test_dashboard_without_width_is_unchanged(self):
        cfg = type("Cfg", (), {
            "listen_host": "127.0.0.1", "listen_port": 1080, "pac_port": 8089,
            "http_connect_port": 0, "w_host": "w.example", "worker_state": "OK",
            "dash_keep": 180, "dec": None, "http_bridge": None,
        })()
        wide = client.render_dashboard(cfg, color=False, width=10**6)
        self.assertEqual(wide, client.render_dashboard(cfg, color=False))


if __name__ == "__main__":
    unittest.main()
