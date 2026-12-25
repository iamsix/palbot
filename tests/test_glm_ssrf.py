"""SSRF guard for the fetch_url tool: python -m unittest discover -s tests -p test_glm_ssrf.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from modules import copilot


class SsrfResolvePinTests(unittest.TestCase):
    """_ssrf_resolve_pin must reject internal targets and fail closed on
    unresolvable hosts.

    The IP/scheme cases use literals so ssrfguard decides without a DNS lookup.
    The unresolvable-host case uses the RFC 2606 .invalid TLD, which never
    resolves, so it stays deterministic with or without network access.
    """

    def test_internal_literal_ips_are_blocked(self):
        for url in [
            "http://127.0.0.1/",
            "http://10.0.0.1/",
            "http://172.16.0.1/",
            "http://192.168.1.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
        ]:
            with self.subTest(url=url):
                with self.assertRaises(copilot.SSRFBlockedError):
                    copilot._ssrf_resolve_pin(url)

    def test_non_http_scheme_is_blocked(self):
        with self.assertRaises(copilot.SSRFBlockedError):
            copilot._ssrf_resolve_pin("ftp://example.com/x")

    def test_public_literal_ip_returns_its_pin(self):
        # A public literal IP passes the guard and hands back the pin the
        # caller feeds to CURLOPT_RESOLVE. No DNS, no socket.
        host, port, ip = copilot._ssrf_resolve_pin("http://93.184.216.34/")
        self.assertEqual((host, port, ip), ("93.184.216.34", 80, "93.184.216.34"))

    def test_unresolvable_host_fails_closed(self):
        # A hostname that doesn't resolve must fail closed (SSRFBlockedError),
        # not leak a raw socket.gaierror out of the guard into the tool loop.
        with self.assertRaises(copilot.SSRFBlockedError):
            copilot._ssrf_resolve_pin("http://nonexistent-xyz123.invalid/")


class FetchPageTextSsrfTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_page_text_raises_for_internal_url(self):
        # The guard runs before any session is opened, so an internal URL
        # never reaches the network.
        cog = copilot.Copilot.__new__(copilot.Copilot)
        cog.bot = SimpleNamespace(logger=Mock())
        with self.assertRaises(copilot.SSRFBlockedError):
            await cog.fetch_page_text("http://127.0.0.1/")


if __name__ == "__main__":
    unittest.main()