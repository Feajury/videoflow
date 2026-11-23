import unittest

from bilibili_api import video_uploader

from videoflow.publish.bilibili import (
    _FallbackVideoUploader,
    _fallback_bilibili_upload_endpoint,
)


class BilibiliUploadEndpointFallbackTests(unittest.TestCase):
    def test_replaces_known_invalid_bda2_host_and_keeps_path(self):
        endpoint = (
            "//upos-jd-upcdnbda2.bilivideo.com/ugcfx/bup"
            "?uploads=&output=json"
        )

        self.assertEqual(
            _fallback_bilibili_upload_endpoint(endpoint),
            "//upos-cs-upcdnbda2.bilivideo.com/ugcfx/bup?uploads=&output=json",
        )

    def test_uploader_rewrites_endpoint_before_first_connection(self):
        preupload = {
            "endpoint": "//upos-jd-upcdnbda2.bilivideo.com/ugcfx/bup",
            "auth": "test-only",
        }

        result = _FallbackVideoUploader._switch_upload_endpoint(
            preupload,
            video_uploader.LINES_INFO["bda2"],
        )

        self.assertEqual(
            result["endpoint"],
            "//upos-cs-upcdnbda2.bilivideo.com/ugcfx/bup",
        )
        self.assertEqual(result["auth"], "test-only")

    def test_leaves_valid_and_similarly_named_hosts_unchanged(self):
        for endpoint in (
            "//upos-cs-upcdnbda2.bilivideo.com/ugcfx/bup",
            "//upos-jd-upcdnbda2.bilivideo.com.evil/ugcfx/bup",
            "//upos-jd-upcdnbldsa.bilivideo.com/ugcfx/bup",
        ):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(_fallback_bilibili_upload_endpoint(endpoint), endpoint)


if __name__ == "__main__":
    unittest.main()
