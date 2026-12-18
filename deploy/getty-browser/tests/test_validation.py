"""Tests for Getty URL validation."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server


class TestUrlValidation(unittest.TestCase):
    def test_valid_search_and_photo_urls(self) -> None:
        valid_urls = [
            "https://www.gettyimages.com/search/2/image?family=editorial&phrase=marc+marquez&sort=newest&page=1",
            "https://gettyimages.com/search/2/image?phrase=max+verstappen",
            "https://www.gettyimages.com/search/2/image",
            "https://www.gettyimages.com/photos/marc-marquez",
            "https://gettyimages.com/photos/max-verstappen-2026?assettype=image&page=2",
            "HTTPS://WWW.GETTYIMAGES.COM/photos/lewis_hamilton_44",
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                self.assertEqual(server.validate_getty_url(url), url)

    def test_rejects_non_string_empty_and_whitespace(self) -> None:
        for bad in (None, 123, ["https://www.gettyimages.com/search/2/image"], "", "   ", "\n"):
            with self.subTest(bad=bad):
                with self.assertRaises(server.InvalidUrlError):
                    server.validate_getty_url(bad)

        with self.assertRaises(server.InvalidUrlError):
            server.validate_getty_url(" https://www.gettyimages.com/search/2/image")
        with self.assertRaises(server.InvalidUrlError):
            server.validate_getty_url("https://www.gettyimages.com/search/2/image\n")
        with self.assertRaises(server.InvalidUrlError):
            server.validate_getty_url("https://www.gettyimages.com/search/2/image?phrase=a b")

    def test_rejects_non_https_and_wrong_hosts(self) -> None:
        bad_urls = [
            "http://www.gettyimages.com/search/2/image?phrase=f1",
            "http://gettyimages.com/photos/f1",
            "ftp://www.gettyimages.com/search/2/image",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "https://media.gettyimages.com/id/123/photo/a.jpg",
            "https://evil.gettyimages.com/search/2/image",
            "https://www.gettyimages.com.evil.com/search/2/image",
            "https://example.com/search/2/image",
            "https://127.0.0.1/search/2/image",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(server.InvalidUrlError):
                    server.validate_getty_url(url)

    def test_rejects_userinfo_port_fragment_and_params(self) -> None:
        bad_urls = [
            "https://user:pass@www.gettyimages.com/search/2/image",
            "https://user@gettyimages.com/photos/marc-marquez",
            "https://www.gettyimages.com:443/search/2/image",
            "https://www.gettyimages.com:8443/photos/marc-marquez",
            "https://www.gettyimages.com/search/2/image#section",
            "https://www.gettyimages.com/search/2/image;jsessionid=123",
            "https://www.gettyimages.com/photos/marc-marquez;foo=bar",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(server.InvalidUrlError):
                    server.validate_getty_url(url)

    def test_rejects_disallowed_paths_and_traversal(self) -> None:
        bad_urls = [
            "https://www.gettyimages.com/",
            "https://www.gettyimages.com/detail/news-photo/marc-2299474047",
            "https://www.gettyimages.com/search/2/video?phrase=f1",
            "https://www.gettyimages.com/search/2/image/extra",
            "https://www.gettyimages.com/search/2/image/",
            "https://www.gettyimages.com/photos/",
            "https://www.gettyimages.com/photos/marc/extra",
            "https://www.gettyimages.com/photos/..",
            "https://www.gettyimages.com/photos/marc%2fmarquez",
            "https://www.gettyimages.com/photos/marc%5cmarquez",
            "https://www.gettyimages.com/photos/marc\\marquez",
            "https://www.gettyimages.com//search/2/image",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(server.InvalidUrlError):
                    server.validate_getty_url(url)

    def test_rejects_overlong_url(self) -> None:
        long_url = "https://www.gettyimages.com/search/2/image?phrase=" + ("a" * 2100)
        with self.assertRaises(server.InvalidUrlError):
            server.validate_getty_url(long_url)


if __name__ == "__main__":
    unittest.main()
