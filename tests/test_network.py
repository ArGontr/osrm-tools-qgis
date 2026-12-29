# -*- coding: utf-8 -*-
import sys
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'plugin'))

from osrm_tools.network import open_http  # noqa: E402


class NetworkTests(unittest.TestCase):
    def test_rejects_non_http_scheme_without_opening(self):
        request = urllib.request.Request('file:///etc/passwd')
        with mock.patch('urllib.request.build_opener') as build_opener:
            with self.assertRaises(ValueError):
                open_http(request, timeout=1)
        build_opener.assert_not_called()

    def test_http_uses_validated_opener(self):
        request = urllib.request.Request('https://example.com/data')
        opener = mock.Mock()
        opener.open.return_value = mock.sentinel.response
        with mock.patch('urllib.request.build_opener', return_value=opener):
            self.assertIs(open_http(request, timeout=7), mock.sentinel.response)
        opener.open.assert_called_once_with(request, timeout=7)


if __name__ == '__main__':
    unittest.main()
