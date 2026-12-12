"""Unit tests for the pure stream-finding / link / error-heuristic helpers.

These exercise the logic in media_kit/downloader/downloader.py without needing a GUI, yt-dlp,
or ffmpeg - the module imports in headless mode (yt_dlp falls back to None).

Run:  python3 -m unittest discover -s tests   (from the repo root)
"""
import base64
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_kit.downloader import downloader as vd  # noqa: E402
D = vd.DownloaderApp


def _b64(blob: bytes, urlsafe: bool = False, pad: bool = True) -> str:
    enc = base64.urlsafe_b64encode if urlsafe else base64.b64encode
    s = enc(blob).decode()
    return s if pad else s.rstrip("=")


class TestDecodeObfuscated(unittest.TestCase):
    URL = "https://cdn.example.com/video/master.m3u8"

    def test_standard_atob(self):
        page = f"var u = atob('{_b64(self.URL.encode())}');"
        self.assertEqual(D._decode_obfuscated(page), self.URL)

    def test_urlsafe_unpadded(self):
        page = f"atob('{_b64(self.URL.encode(), urlsafe=True, pad=False)}')"
        self.assertEqual(D._decode_obfuscated(page), self.URL)

    def test_non_media_base64_is_ignored(self):
        page = f"atob('{_b64(b'hello world')}')"
        self.assertEqual(D._decode_obfuscated(page), "")

    def test_no_atob_returns_empty(self):
        self.assertEqual(D._decode_obfuscated("<html>no base64 here</html>"), "")


class TestFindStreams(unittest.TestCase):
    def test_escaped_urls_and_ranking(self):
        page = (
            '<video src="https://cdn.e/v/240p_video.mp4"></video>\n'
            'https://cdn.e/v/index.m3u8\n'
            'https://cdn.e/v/720p.mp4\n'
            'https://cdn.e/v/1080p.mpd\n'
            '<img src="https://cdn.e/thumbs/526x298.webm">\n'
        )
        media, _ = D._find_streams(page, "https://site.e/page")
        self.assertEqual(media, [
            "https://cdn.e/v/index.m3u8",   # master/playlist names rank first
            "https://cdn.e/v/1080p.mpd",    # then manifests, higher res first
            "https://cdn.e/v/720p.mp4",
            "https://cdn.e/v/240p_video.mp4",
        ])

    def test_finds_base64_hidden_stream(self):
        page = f"<script>var u = atob('{_b64(b'https://cdn.e/v/master.m3u8')}');</script>"
        media, _ = D._find_streams(page, "https://site.e/")
        self.assertEqual(media, ["https://cdn.e/v/master.m3u8"])

    def test_drops_truncated_mp4_before_m3u8(self):
        # A quoted "..._TPL_.av1.mp4.m3u8" is matched in full by REL_MEDIA_RE but
        # also yields a bogus "..._TPL_.av1.mp4" from ABS_MEDIA_RE - drop the latter.
        page = '"https://cdn.e/v/_TPL_.av1.mp4.m3u8"'
        media, _ = D._find_streams(page, "https://site.e/")
        self.assertEqual(media, ["https://cdn.e/v/_TPL_.av1.mp4.m3u8"])

    def test_does_not_truncate_candidates(self):
        # the download loop raises old [:6]; _find_streams must return everything
        page = "\n".join(f"https://cdn.e/v/clip{i}.mp4" for i in range(10))
        media, _ = D._find_streams(page, "https://site.e/")
        self.assertEqual(len(media), 10)

    def test_iframes_skip_ads(self):
        page = (
            '<iframe src="https://player.vimeo.com/video/123"></iframe>'
            '<iframe src="https://doubleclick.net/ad"></iframe>'
        )
        _, iframes = D._find_streams(page, "https://site.e/")
        self.assertEqual(iframes, ["https://player.vimeo.com/video/123"])


class TestPreviewFilter(unittest.TestCase):
    def test_preview_keywords(self):
        self.assertTrue(D._looks_like_preview("https://x/thumb.mp4"))
        self.assertTrue(D._looks_like_preview("https://x/poster_720p.webm"))

    def test_small_dimension_webm(self):
        self.assertTrue(D._looks_like_preview("https://x/526x298.webm"))

    def test_real_video_not_preview(self):
        self.assertFalse(D._looks_like_preview("https://x/main_1080p.mp4"))


class TestKvs(unittest.TestCase):
    LIC = "12345678901234567890123456789012"

    def test_license_token_shape(self):
        tok = D._kvs_license_token("$" + self.LIC)
        self.assertIsInstance(tok, list)
        self.assertGreaterEqual(len(tok), 32)
        self.assertTrue(all(isinstance(x, int) and 0 <= x <= 9 for x in tok))

    def test_real_url_passthrough(self):
        self.assertEqual(D._kvs_real_url("https://x/v.mp4", "")[0:8], "https://")

    def test_real_url_no_license(self):
        out = D._kvs_real_url("function/0/https://cdn.x/a/b/v.mp4", "")
        self.assertEqual(out, "https://cdn.x/a/b/v.mp4")

    def test_real_url_unscrambles_with_license(self):
        h = "0123456789abcdef0123456789abcdef"  # exactly 32 chars
        out = D._kvs_real_url(f"function/0/https://cdn.x/a/b/{h}/v.mp4", self.LIC)
        self.assertTrue(out.startswith("https://cdn.x/a/b/"))
        self.assertTrue(out.endswith("/v.mp4"))
        self.assertEqual(len(out.split("/")[-2]), 32)  # hash stayed 32 chars


class TestLinks(unittest.TestCase):
    def test_is_link(self):
        self.assertTrue(D._is_link("https://x.com/v"))
        self.assertTrue(D._is_link("www.x.com/v"))
        self.assertTrue(D._is_link("sub.domain.com/path"))
        self.assertFalse(D._is_link("just some words"))
        self.assertFalse(D._is_link("file.mp4"))

    def test_normalize_link(self):
        self.assertEqual(D._normalize_link("youtube.com/watch?v=1"),
                         "https://youtube.com/watch?v=1")
        self.assertEqual(D._normalize_link("https://x.com"), "https://x.com")

    def test_site_of(self):
        self.assertEqual(D._site_of("https://www.example.com/v"), "example.com")
        self.assertEqual(D._site_of("https://sub.example.co.uk/x"), "sub.example.co.uk")
        self.assertEqual(D._site_of("https://example.com:8080/x"), "example.com")
        self.assertEqual(D._site_of("https://user:pass@example.com/x"), "example.com")


class TestDirectStreams(unittest.TestCase):
    def test_headers_for_known_cdn(self):
        h = D._direct_stream_headers("https://video7.xhcdn.com/key=x/720p.h264.mp4")
        self.assertEqual(h, {"Referer": "https://xhamster.com/",
                             "Origin": "https://xhamster.com"})

    def test_no_headers_for_page(self):
        self.assertIsNone(D._direct_stream_headers("https://example.com/watch?v=1"))

    def test_headers_for_pornhub_cdn(self):
        h = D._direct_stream_headers("https://di.phncdn.com/videos/x/720p.mp4")
        self.assertEqual(h, {"Referer": "https://www.pornhub.com/",
                             "Origin": "https://www.pornhub.com"})

    def test_headers_for_xnxx_cdn(self):
        h = D._direct_stream_headers(
            "https://hls-cdn77.xnxx-cdn.com/x/3/hls-720p-52c18.m3u8")
        self.assertEqual(h, {"Referer": "https://www.xnxx.com/",
                             "Origin": "https://www.xnxx.com"})

    def test_headers_for_redtube_cdn(self):
        h = D._direct_stream_headers(
            "https://ev-h-ph.rdtcdn.com/hls/x/videos/index-v1-a1.m3u8")
        self.assertEqual(h, {"Referer": "https://www.redtube.com/",
                             "Origin": "https://www.redtube.com"})

    def test_headers_for_youporn_cdn(self):
        h = D._direct_stream_headers(
            "https://ev-h.ypncdn.com/hls/x/14793913/1080p.mp4/index-v1-a1.m3u8")
        self.assertEqual(h, {"Referer": "https://www.youporn.com/",
                             "Origin": "https://www.youporn.com"})

    def test_headers_for_spankbang_cdn(self):
        h = D._direct_stream_headers(
            "https://hls-uranus.sb-cd.com/hls/1/7/17058116-480p.mp4/index-v1-a1.m3u8")
        self.assertEqual(h, {"Referer": "https://spankbang.com/",
                             "Origin": "https://spankbang.com"})

    def test_stream_piece_detection(self):
        self.assertTrue(D._is_stream_piece("https://x/v/seg-1.m4s"))
        self.assertTrue(D._is_stream_piece("https://x/v/init_0.mp4"))
        self.assertFalse(D._is_stream_piece("https://x/v/master.m3u8"))


class TestHeuristics(unittest.TestCase):
    def test_friendly_messages(self):
        self.assertIn("DRM", D._friendly(Exception("This video uses DRM")))
        self.assertIn("stream link", D._friendly(Exception("HTTP 403 Forbidden: .m3u8")))
        self.assertIsNone(D._friendly(Exception("something entirely novel")))

    def test_blocked_and_unsupported(self):
        self.assertTrue(D._is_blocked(Exception("HTTP 403 Forbidden")))
        self.assertTrue(D._is_blocked(Exception("Cloudflare challenge detected")))
        self.assertTrue(D._is_unsupported(Exception("Unsupported URL: foo")))
        self.assertFalse(D._is_unsupported(Exception("HTTP 403 Forbidden")))

    def test_ver_tuple(self):
        self.assertEqual(vd._ver_tuple("2024.05.01"), (2024, 5, 1))
        self.assertEqual(vd._ver_tuple("nightly"), ())

    def test_video_bitrate(self):
        self.assertEqual(vd._video_bitrate(1080, False), "8.0M")
        self.assertEqual(vd._video_bitrate(1080, True), "5.6M")

    def test_page_title(self):
        page = "<html><head><title>My Video Title</title></head></html>"
        fake_yu = mock.Mock()
        fake_yu.utils.sanitize_filename = lambda s, restricted=False: s
        with mock.patch.object(vd, "yt_dlp", fake_yu):
            self.assertEqual(D._page_title(page, "https://x.com"), "My Video Title")


class TestStreamFileBase(unittest.TestCase):
    def test_name_from_url(self):
        with tempfile.TemporaryDirectory() as d:
            base = D._stream_file_base("https://x.com/026/154/910/720p.h264.mp4", d)
            self.assertEqual(base, "Video 026-154-910 720p")

    def test_name_avoids_collision(self):
        with tempfile.TemporaryDirectory() as d:
            url = "https://x.com/026/154/910/720p.h264.mp4"
            first = D._stream_file_base(url, d)
            with open(os.path.join(d, first + ".mp4"), "w") as f:
                f.write("x")
            second = D._stream_file_base(url, d)
            self.assertEqual(second, first + " 2")


if __name__ == "__main__":
    unittest.main()
