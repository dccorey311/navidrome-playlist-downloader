from __future__ import annotations

import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock, patch

fake_yt_dlp = types.ModuleType("yt_dlp")
fake_networking = types.ModuleType("yt_dlp.networking")
fake_impersonate = types.ModuleType("yt_dlp.networking.impersonate")


class _ImpersonateTarget:
    @staticmethod
    def from_str(value):
        return value


fake_impersonate.ImpersonateTarget = _ImpersonateTarget
fake_networking.impersonate = fake_impersonate
fake_yt_dlp.networking = fake_networking
fake_yt_dlp.utils = types.SimpleNamespace(YoutubeDLError=Exception)
sys.modules.setdefault("yt_dlp", fake_yt_dlp)
sys.modules.setdefault("yt_dlp.networking", fake_networking)
sys.modules.setdefault("yt_dlp.networking.impersonate", fake_impersonate)

import feeds
from feeds import (
    NO_ENTRIES_MSG,
    VIDEO_ONLY_MSG,
    browse_playlist,
    extract_flat_playlist,
)


class _Config:
    def __init__(self, state_dir: str):
        self.STATE_DIR = state_dir
        self.DOWNLOAD_DIR = state_dir
        self.TEMP_DIR = state_dir
        self.YTDL_OPTIONS = {}


class ExtractFlatPlaylistTests(unittest.TestCase):
    def _assert_guarded(self):
        import socket
        with self.assertRaises(socket.gaierror):
            socket.getaddrinfo("127.0.0.1", 80)

    def test_extraction_runs_under_the_socket_guard(self):
        """A scan follows redirects in the main process: every connection it makes,
        including those made while a lazy playlist is iterated, must be checked."""
        test = self
        iterated = []

        def lazy_entries():
            test._assert_guarded()
            iterated.append(True)
            yield {"_type": "url", "id": "v1", "title": "One", "duration": 1,
                   "webpage_url": "https://example.com/v1"}

        class FakeYDL:
            def __init__(self, params=None):
                self.params = dict(params or {})

            def close(self):
                pass

            def extract_info(self, url, download=False):
                test._assert_guarded()
                return {"_type": "playlist", "entries": lazy_entries()}

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(feeds.yt_dlp, "YoutubeDL", FakeYDL, create=True):
            info, entries = extract_flat_playlist(_Config(tmp), "https://example.com/pl", 5)

        self.assertEqual(iterated, [True])
        self.assertEqual([e["id"] for e in entries], ["v1"])
        import socket
        socket.getaddrinfo("127.0.0.1", 80)  # outside the scan: untouched

    def test_descends_one_level_when_root_entries_are_nested_collections(self):
        responses = iter(
            [
                {
                    "_type": "channel",
                    "entries": [
                        {
                            "_type": "url",
                            "ie_key": "YoutubeTab",
                            "title": "Channel - Videos",
                            "url": "https://example.com/videos",
                            "webpage_url": "https://example.com/videos",
                        }
                    ],
                },
                {
                    "_type": "playlist",
                    "entries": [
                        {
                            "_type": "url",
                            "ie_key": "Youtube",
                            "id": "v1",
                            "title": "One",
                            "duration": 10,
                            "webpage_url": "https://example.com/v1",
                        }
                    ],
                },
            ]
        )

        class _FakeYDL:
            def __init__(self, params):
                self.params = params

            def close(self):
                pass

            def extract_info(self, url, download=False):
                return next(responses)

        cfg = _Config(tempfile.mkdtemp())
        with patch("feeds.yt_dlp.YoutubeDL", _FakeYDL, create=True):
            info, entries = extract_flat_playlist(cfg, "https://example.com/channel", 50)

        self.assertEqual(info.get("_type"), "playlist")
        self.assertEqual([entry["webpage_url"] for entry in entries], ["https://example.com/v1"])

    def test_extra_opts_applied_on_top_of_config_options(self):
        captured: dict = {}

        class _FakeYDL:
            def __init__(self, params):
                captured.update(params)
                self.params = dict(params)

            def close(self):
                pass

            def extract_info(self, url, download=False):
                return {"_type": "video"}

        cfg = _Config(tempfile.mkdtemp())
        with patch("feeds.yt_dlp.YoutubeDL", _FakeYDL, create=True):
            extract_flat_playlist(cfg, "https://example.com/v1", 50, extra_opts={"cookiefile": "x"})

        self.assertEqual(captured.get("cookiefile"), "x")


def _make_scan_capturing_fake_ydl(captured_params: list, entries: list[dict]):
    class _FakeYDL:
        def __init__(self, params):
            captured_params.append(params)
            self.params = dict(params)

        def close(self):
            pass

        def extract_info(self, url, download=False):
            return {"_type": "channel", "title": "Channel", "entries": entries}

    return _FakeYDL


class BrowsePlaylistTests(unittest.IsolatedAsyncioTestCase):
    """browse_playlist is a read-only flat probe backing the Browse dialog."""

    URL = "https://example.com/playlist"

    def _config(self):
        cfg = _Config("unused")
        cfg.ALLOW_PRIVATE_ADDRESSES = False
        return cfg

    async def _browse(self, extract, *, cfg=None, limit=0, url_error=None):
        validate = MagicMock(return_value=url_error)
        with patch("feeds.validate_url", validate), patch(
            "feeds.extract_flat_playlist", extract
        ):
            result = await browse_playlist(
                cfg or self._config(), self.URL, limit
            )
        return result, validate

    async def test_maps_entries_to_minimal_shape(self):
        info = {"_type": "playlist", "title": "My List", "id": "PL1"}
        entries = [
            {"id": "a", "webpage_url": "https://example.com/a", "url": "https://x/ignored",
             "title": "A", "duration": 61, "thumbnail": "https://example.com/a.jpg"},
            {"id": "b", "url": "https://example.com/b", "duration": 12.5},
            {"id": "c", "url": "https://example.com/c", "title": "C", "duration": "1:02"},
            {"id": "d", "url": "https://example.com/d", "title": "D", "duration": True},
        ]
        extract = MagicMock(return_value=(info, entries))
        result, _ = await self._browse(extract)

        self.assertEqual(
            result,
            {
                "status": "ok",
                "title": "My List",
                "entries": [
                    {"url": "https://example.com/a", "title": "A", "duration": 61},
                    {"url": "https://example.com/b", "title": "https://example.com/b", "duration": 12.5},
                    {"url": "https://example.com/c", "title": "C", "duration": None},
                    {"url": "https://example.com/d", "title": "D", "duration": None},
                ],
            },
        )

    async def test_title_falls_back_to_url(self):
        extract = MagicMock(
            return_value=({"_type": "channel"}, [{"url": "https://example.com/a"}])
        )
        result, _ = await self._browse(extract)
        self.assertEqual(result["title"], self.URL)

    async def test_skips_non_dict_and_urlless_entries(self):
        extract = MagicMock(
            return_value=(
                {"_type": "playlist", "title": "L"},
                ["junk", None, {"title": "no url"}, {"url": "https://example.com/ok", "title": "Ok"}],
            )
        )
        result, _ = await self._browse(extract)
        self.assertEqual(result["status"], "ok")
        self.assertEqual([e["url"] for e in result["entries"]], ["https://example.com/ok"])

    async def test_single_video_is_rejected(self):
        extract = MagicMock(return_value=({"_type": "video", "title": "V"}, []))
        result, _ = await self._browse(extract)
        self.assertEqual(result, {"status": "error", "msg": VIDEO_ONLY_MSG})

    async def test_empty_playlist_is_rejected(self):
        extract = MagicMock(return_value=({"_type": "playlist", "title": "L"}, []))
        result, _ = await self._browse(extract)
        self.assertEqual(result, {"status": "error", "msg": NO_ENTRIES_MSG})
        self.assertNotEqual(NO_ENTRIES_MSG, VIDEO_ONLY_MSG)

    async def test_playlist_with_only_unusable_entries_is_rejected(self):
        extract = MagicMock(
            return_value=({"_type": "channel", "title": "L"}, ["junk", None, {"title": "no url"}])
        )
        result, _ = await self._browse(extract)
        self.assertEqual(result, {"status": "error", "msg": NO_ENTRIES_MSG})

    async def test_blocked_url_never_reaches_the_extractor(self):
        extract = MagicMock()
        result, validate = await self._browse(extract, url_error="Blocked address")
        self.assertEqual(result, {"status": "error", "msg": "Blocked address"})
        extract.assert_not_called()
        validate.assert_called_once()
        self.assertEqual(validate.call_args.args[0], self.URL)
        self.assertFalse(validate.call_args.kwargs["allow_private"])

    async def test_guard_honours_allow_private_and_scan_proxy(self):
        cfg = self._config()
        cfg.ALLOW_PRIVATE_ADDRESSES = True
        cfg.YTDL_OPTIONS = {"proxy": "http://proxy.local:3128"}
        extract = MagicMock(return_value=({"_type": "playlist"}, [{"url": "https://example.com/a"}]))
        _, validate = await self._browse(extract, cfg=cfg)
        self.assertTrue(validate.call_args.kwargs["allow_private"])
        self.assertTrue(validate.call_args.kwargs["proxies"])

    async def test_extractor_error_becomes_error_status(self):
        extract = MagicMock(
            side_effect=feeds.yt_dlp.utils.YoutubeDLError("boom")
        )
        result, _ = await self._browse(extract)
        self.assertEqual(result["status"], "error")
        self.assertIn("boom", result["msg"])

    async def test_extractor_crash_becomes_error_status(self):
        extract = MagicMock(side_effect=AttributeError("'NoneType' object has no attribute 'strip'"))
        result, _ = await self._browse(extract)
        self.assertEqual(result["status"], "error")
        self.assertIn("has no attribute 'strip'", result["msg"])

    async def test_unresolvable_url(self):
        extract = MagicMock(return_value=(None, []))
        result, _ = await self._browse(extract)
        self.assertEqual(result, {"status": "error", "msg": "Could not resolve URL"})

    async def test_limit_zero_means_no_playlistend(self):
        extract = MagicMock(return_value=({"_type": "playlist"}, [{"url": "https://example.com/a"}]))
        await self._browse(extract, limit=0)
        self.assertIsNone(extract.call_args.args[2])

    async def test_negative_limit_means_no_playlistend(self):
        extract = MagicMock(return_value=({"_type": "playlist"}, [{"url": "https://example.com/a"}]))
        await self._browse(extract, limit=-3)
        self.assertIsNone(extract.call_args.args[2])

    async def test_positive_limit_is_passed_as_playlistend(self):
        extract = MagicMock(return_value=({"_type": "playlist"}, [{"url": "https://example.com/a"}]))
        await self._browse(extract, limit=5)
        self.assertEqual(extract.call_args.args[2], 5)
        self.assertEqual(extract.call_args.args[1], self.URL)

    async def test_probe_suppresses_playlist_sidecar_files(self):
        """Through the real extractor: no playlist-level files are written."""
        captured_params: list = []
        fake_ydl = _make_scan_capturing_fake_ydl(
            captured_params, [{"id": "v1", "title": "One", "webpage_url": "https://example.com/v1"}]
        )
        cfg = self._config()
        cfg.YTDL_OPTIONS = {"writeinfojson": True}
        with patch("feeds.validate_url", return_value=None), patch(
            "feeds.yt_dlp.YoutubeDL", fake_ydl, create=True
        ):
            result = await browse_playlist(cfg, self.URL, 0)
        self.assertEqual(result["status"], "ok")
        self.assertFalse(captured_params[0]["allow_playlist_files"])
        self.assertNotIn("playlistend", captured_params[0])


if __name__ == "__main__":
    unittest.main()
