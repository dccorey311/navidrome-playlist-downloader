"""Tests for pure helpers in ``main`` (legacy API migration, logging, JSON serializer)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import unittest
from unittest.mock import patch

import main


class ParseLogLevelTests(unittest.TestCase):
    def test_valid_levels(self):
        self.assertEqual(main.parseLogLevel("INFO"), logging.INFO)
        self.assertEqual(main.parseLogLevel("debug"), logging.DEBUG)

    def test_invalid_returns_none(self):
        self.assertIsNone(main.parseLogLevel("not_a_level"))
        self.assertIsNone(main.parseLogLevel(123))
        # Attributes of the logging module that are not levels.
        self.assertIsNone(main.parseLogLevel("basic_format"))
        self.assertIsNone(main.parseLogLevel("NOTSET"))

    def test_none_silences_everything(self):
        # Documented in the README since the variable was added, but used to
        # fall back to INFO.
        self.assertGreater(main.parseLogLevel("NONE"), logging.CRITICAL)
        self.assertGreater(main.parseLogLevel("none"), logging.CRITICAL)


class ObjectSerializerTests(unittest.TestCase):
    def test_dict_like_object(self):
        class Obj:
            def __init__(self):
                self.a = 1

        ser = main.ObjectSerializer()
        self.assertEqual(json.loads(ser.encode(Obj())), {"a": 1})

    def test_generator_becomes_list(self):
        ser = main.ObjectSerializer()

        def gen():
            yield 1
            yield 2

        self.assertEqual(json.loads(ser.encode(gen())), [1, 2])

    def test_string_not_split_to_chars(self):
        ser = main.ObjectSerializer()
        self.assertEqual(json.loads(ser.encode("hello")), "hello")


class FrontendSafeTests(unittest.TestCase):
    def test_only_expected_keys(self):
        safe = main.config.frontend_safe()
        for key in main.Config._FRONTEND_KEYS:
            self.assertIn(key, safe)
        self.assertNotIn("YTDL_OPTIONS", safe)
        self.assertNotIn("DOWNLOAD_DIR", safe)


if __name__ == "__main__":
    unittest.main()


class WarnIfCookiefileShadowedTests(unittest.TestCase):
    """Issue #881: an uploaded cookies file wins over an operator-configured
    cookiefile, and used to do so with no way for anyone to notice."""

    def setUp(self):
        self._saved = main.config.YTDL_OPTIONS
        main.config.YTDL_OPTIONS = dict(self._saved)

    def tearDown(self):
        main.config.YTDL_OPTIONS = self._saved

    def test_warns_when_a_different_cookiefile_is_configured(self):
        main.config.YTDL_OPTIONS["cookiefile"] = "/cookies/cookies.txt"
        with self.assertLogs("main", level="WARNING") as cm:
            main.warn_if_cookiefile_shadowed()
        joined = "\n".join(cm.output)
        self.assertIn("/cookies/cookies.txt", joined)
        self.assertIn(main.COOKIES_PATH, joined)

    def test_silent_when_no_cookiefile_configured(self):
        main.config.YTDL_OPTIONS.pop("cookiefile", None)
        with self.assertNoLogs("main", level="WARNING"):
            main.warn_if_cookiefile_shadowed()

    def test_silent_when_configured_file_is_the_uploaded_one(self):
        # The steady state after an upload: re-running must not nag.
        main.config.YTDL_OPTIONS["cookiefile"] = main.COOKIES_PATH
        with self.assertNoLogs("main", level="WARNING"):
            main.warn_if_cookiefile_shadowed()

    def test_silent_on_non_string_or_empty_values(self):
        for value in (None, "", 0, [], {}):
            main.config.YTDL_OPTIONS["cookiefile"] = value
            with self.assertNoLogs("main", level="WARNING"):
                main.warn_if_cookiefile_shadowed()


class WatchOptionsFileTests(unittest.IsolatedAsyncioTestCase):
    """The hot reload has to survive the file being replaced, which is how
    editors, `sed -i` and config tools save it."""

    async def _wait_for(self, predicate, timeout=10.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while not predicate():
            if asyncio.get_running_loop().time() > deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def test_reloads_after_every_atomic_replace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'opts.json')
            with open(path, 'w') as f:
                f.write('{}')
            calls = []

            async def on_change():
                calls.append(1)

            stop = asyncio.Event()
            with patch.object(main.config, 'YTDL_OPTIONS_FILE', path):
                task = asyncio.create_task(main._watch_options_file(on_change, debounce=50, stop_event=stop))
                try:
                    await asyncio.sleep(0.5)  # let the watcher attach
                    for expected, body in enumerate(('{"a": 1}', '{"a": 22}'), start=1):
                        tmp_path = path + '.tmp'
                        with open(tmp_path, 'w') as f:
                            f.write(body)
                        os.replace(tmp_path, path)
                        self.assertTrue(await self._wait_for(lambda: len(calls) >= expected),
                                        f'replace #{expected} was not noticed')
                    with open(path, 'a') as f:
                        f.write(' ')
                    self.assertTrue(await self._wait_for(lambda: len(calls) >= 3),
                                    'an in-place edit after the replaces was not noticed')
                finally:
                    stop.set()
                    await asyncio.wait_for(task, timeout=5)

    async def test_ignores_other_files_in_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'opts.json')
            with open(path, 'w') as f:
                f.write('{}')
            calls = []

            async def on_change():
                calls.append(1)

            stop = asyncio.Event()
            with patch.object(main.config, 'YTDL_OPTIONS_FILE', path):
                task = asyncio.create_task(main._watch_options_file(on_change, debounce=50, stop_event=stop))
                try:
                    await asyncio.sleep(0.5)
                    with open(os.path.join(tmp, 'other.txt'), 'w') as f:
                        f.write('x')
                    await asyncio.sleep(1.0)
                    self.assertEqual(calls, [])
                finally:
                    stop.set()
                    await asyncio.wait_for(task, timeout=5)
