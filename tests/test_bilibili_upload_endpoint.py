import unittest
from unittest.mock import patch

from bilibili_api import video_uploader

from videoflow.publish.bilibili import (
    _FallbackVideoUploader,
    _fallback_bilibili_upload_endpoint,
)

_TEST_FALLBACKS = {
    "//upos-broken.example.com": "//upos-fallback.example.com",
}


class BilibiliUploadEndpointFallbackTests(unittest.TestCase):
    def test_replaces_known_invalid_host_and_keeps_path(self):
        endpoint = (
            "//upos-broken.example.com/ugcfx/bup"
            "?uploads=&output=json"
        )

        with patch(
            "videoflow.publish.bilibili.get_upos_endpoint_fallbacks",
            return_value=_TEST_FALLBACKS,
        ):
            self.assertEqual(
                _fallback_bilibili_upload_endpoint(endpoint),
                "//upos-fallback.example.com/ugcfx/bup?uploads=&output=json",
            )

    def test_uploader_rewrites_endpoint_before_first_connection(self):
        preupload = {
            "endpoint": "//upos-broken.example.com/ugcfx/bup",
            "auth": "test-only",
        }

        with patch(
            "videoflow.publish.bilibili.get_upos_endpoint_fallbacks",
            return_value=_TEST_FALLBACKS,
        ):
            result = _FallbackVideoUploader._switch_upload_endpoint(
                preupload,
                video_uploader.LINES_INFO["bda2"],
            )

        self.assertEqual(
            result["endpoint"],
            "//upos-fallback.example.com/ugcfx/bup",
        )
        self.assertEqual(result["auth"], "test-only")

    def test_leaves_valid_and_similarly_named_hosts_unchanged(self):
        with patch(
            "videoflow.publish.bilibili.get_upos_endpoint_fallbacks",
            return_value=_TEST_FALLBACKS,
        ):
            for endpoint in (
                "//upos-fallback.example.com/ugcfx/bup",
                "//upos-broken.example.com.evil/ugcfx/bup",
                "//upos-other.example.com/ugcfx/bup",
            ):
                with self.subTest(endpoint=endpoint):
                    self.assertEqual(_fallback_bilibili_upload_endpoint(endpoint), endpoint)


if __name__ == "__main__":
    unittest.main()
