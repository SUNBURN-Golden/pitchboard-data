import unittest

from pbdata.collect.net import request_safe_url


class RequestSafeUrlTests(unittest.TestCase):
    def test_space_in_path_is_encoded(self):
        self.assertEqual(
            request_safe_url("https://example.org/pdf/events/Black Orchid Weekend Registration Form - 2026.pdf"),
            "https://example.org/pdf/events/Black%20Orchid%20Weekend%20Registration%20Form%20-%202026.pdf",
        )

    def test_existing_escapes_and_query_kept(self):
        url = "https://example.org/a%20b/c.pdf?x=1&y=a%2Fb"
        self.assertEqual(request_safe_url(url), url)

    def test_space_and_non_ascii_in_query(self):
        self.assertEqual(request_safe_url("https://example.org/s?q=a b&t=한"), "https://example.org/s?q=a%20b&t=%ED%95%9C")

    def test_plain_url_untouched(self):
        url = "https://example.org/submit/?a=1#top"
        self.assertEqual(request_safe_url(url), url)


if __name__ == "__main__":
    unittest.main()
