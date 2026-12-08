import ssl
import sys
import unittest
import ytws_client as client
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

class WorkerUrlValidationTests(unittest.TestCase):
    def test_rebranded_default_paths(self):
        args = client.parse_args([])
        self.assertTrue(args.config.endswith("youtube-ws-proxy.toml"))
        self.assertTrue(args.log_file.endswith("youtube-ws-proxy.log"))

    def test_https_url_with_default_port(self):
        host, port = client.validate_worker_url(
            "https://NAME.SUBDOMAIN.workers.dev"
        )
        self.assertEqual(host, "name.subdomain.workers.dev")
        self.assertEqual(port, 443)

    def test_https_url_accepts_trailing_slash_and_custom_port(self):
        host, port = client.validate_worker_url(
            "https://example.workers.dev:8443/"
        )
        self.assertEqual(host, "example.workers.dev")
        self.assertEqual(port, 8443)

    def test_rejected_http_url(self):
        with self.assertRaisesRegex(
            client.ConfigurationError,
            "должен использовать HTTPS",
        ):
            client.validate_worker_url("http://example.workers.dev")

    def test_rejected_missing_scheme(self):
        with self.assertRaisesRegex(
            client.ConfigurationError,
            "начинаться с https://",
        ):
            client.validate_worker_url("example.workers.dev")

    def test_rejected_unsupported_scheme(self):
        with self.assertRaisesRegex(
            client.ConfigurationError,
            "должен использовать HTTPS",
        ):
            client.validate_worker_url("ftp://example.workers.dev")

    def test_rejected_urls_without_valid_hostname(self):
        for value in (
            "https://",
            "https:///path",
            "https://:443",
            "https://[invalid",
        ):
            with self.subTest(value=value):
                with self.assertRaises(client.ConfigurationError):
                    client.validate_worker_url(value)

    def test_rejected_malformed_or_extra_url_parts(self):
        for value in (
            "https://user:pass@example.workers.dev",
            "https://example.workers.dev/path",
            "https://example.workers.dev?token=test",
            "https://example.workers.dev#fragment",
            "https://example.workers.dev:bad",
            "https://worker。example.com",
            "https://bad_name.example.com",
        ):
            with self.subTest(value=value):
                with self.assertRaises(client.ConfigurationError):
                    client.validate_worker_url(value)

    def test_build_cfg_keeps_tls_verification_enabled(self):
        args = client.parse_args([
            "--worker",
            "https://example.workers.dev",
            "--token",
            "TEST_TOKEN",
            "--no-log",
        ])
        cfg = client.build_cfg(args)
        self.assertEqual(cfg.w_host, "example.workers.dev")
        self.assertEqual(cfg.w_port, 443)
        self.assertIsNotNone(cfg.w_ssl)
        self.assertEqual(cfg.w_ssl.verify_mode, ssl.CERT_REQUIRED)

    def test_build_cfg_rejects_http_before_returning_config(self):
        args = client.parse_args([
            "--worker",
            "http://example.workers.dev",
            "--token",
            "TEST_TOKEN",
            "--no-log",
        ])
        with self.assertRaises(client.ConfigurationError):
            client.build_cfg(args)


if __name__ == "__main__":
    unittest.main()
