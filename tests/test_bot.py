"""Offline unit tests for quran_bot, quran_retry, and verify_quran_pool."""
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import quran_bot
import quran_retry
import verify_quran_pool

SGT = timezone(timedelta(hours=8))


class _FakeResp(io.BytesIO):
    def __init__(self, obj):
        super().__init__(json.dumps(obj).encode("utf-8"))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class TestQuranBotIntegrity(unittest.TestCase):
    def setUp(self):
        self.pool = quran_bot.load_pool()
        self.assertTrue(self.pool)
        self.sample = dict(self.pool[0])

    def test_valid_verse_passes(self):
        self.assertTrue(quran_bot.verify_verse_integrity(self.sample))

    def test_altered_arabic_rejected(self):
        bad = dict(self.sample, arabic=self.sample["arabic"] + "!")
        with self.assertRaises(RuntimeError):
            quran_bot.verify_verse_integrity(bad)

    def test_altered_translation_rejected(self):
        bad = dict(self.sample, translation=self.sample["translation"] + " ")
        with self.assertRaises(RuntimeError):
            quran_bot.verify_verse_integrity(bad)

    def test_altered_surah_name_rejected(self):
        bad = dict(self.sample, surah_name="Wrong-Surah")
        with self.assertRaises(RuntimeError):
            quran_bot.verify_verse_integrity(bad)

    def test_invisible_char_rejected(self):
        bad = dict(self.sample, arabic="\u200b" + self.sample["arabic"])
        with self.assertRaises(RuntimeError):
            quran_bot.verify_verse_integrity(bad)

    def test_missing_manifest_rejected(self):
        with mock.patch.object(quran_bot, "MANIFEST_FILE", "/nonexistent/manifest.json"):
            with self.assertRaises(RuntimeError):
                quran_bot.verify_verse_integrity(self.sample)

    def test_unlisted_verse_rejected(self):
        bad = dict(self.sample, surah_num=999, ayah_num=1)
        with self.assertRaises(RuntimeError):
            quran_bot.verify_verse_integrity(bad)


class TestQuranBotPosting(unittest.TestCase):
    def test_zernio_single_and_thread_payload(self):
        captured = []

        def fake_urlopen(req, timeout=30):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp({"post": {"_id": "z123"}})

        with mock.patch.object(quran_bot, "load_zernio", return_value={"api_key": "k", "account_id": "acc1"}), \
             mock.patch.object(quran_bot.urllib.request, "urlopen", side_effect=fake_urlopen):
            quran_bot.zernio_post(["single post"])
            quran_bot.zernio_post(["part 1", "part 2"])

        single, thread = captured
        self.assertEqual(single["content"], "single post")
        self.assertNotIn("threadItems", single)
        self.assertNotIn("platformSpecificData", single["platforms"][0])

        self.assertEqual(thread["content"], "part 1")
        self.assertNotIn("threadItems", thread)
        self.assertEqual(
            thread["platforms"][0]["platformSpecificData"]["threadItems"],
            [{"content": "part 1"}, {"content": "part 2"}],
        )

    def test_get_zernio_post_id(self):
        self.assertEqual(quran_bot.get_zernio_post_id({"post": {"_id": "abc"}}), "abc")
        self.assertEqual(quran_bot.get_zernio_post_id({"post": {"id": "def"}}), "def")
        self.assertEqual(quran_bot.get_zernio_post_id({"id": "ghi"}), "ghi")
        for bad in (None, {}, {"post": {}}, {"post": "not-a-dict"}):
            with self.assertRaises(RuntimeError):
                quran_bot.get_zernio_post_id(bad)

    def test_x_weighted_len_threads_verse_18_13(self):
        pool = quran_bot.load_pool()
        v18_13 = next(v for v in pool if v["surah_num"] == 18 and v["ayah_num"] == 13)
        full, _ = quran_bot.build_full(v18_13)
        self.assertEqual(len(full), 280)
        self.assertEqual(quran_bot.x_weighted_len(full), 281)

        calls = []

        def fake_xurl(args):
            calls.append(args)
            return json.dumps({"data": {"id": f"tw{len(calls)}"}})

        with mock.patch.object(quran_bot, "xurl_cmd", side_effect=fake_xurl):
            _, mode = quran_bot.post_x(full, v18_13)

        self.assertTrue(mode.startswith("thread("))
        self.assertGreaterEqual(len(calls), 2)
        for args in calls:
            text = args[1] if args[0] == "post" else args[2]
            self.assertLessEqual(quran_bot.x_weighted_len(text), quran_bot.MAX_TWEET)

    def test_chunk_text_weighted_len(self):
        # 50 'ḥ' chars = 100 weighted; two words + space = 201 weighted
        text = " ".join(["ḥ" * 50] * 3)
        chunks_200 = quran_bot.chunk_text(text, max_len=200, len_fn=quran_bot.x_weighted_len)
        self.assertEqual(len(chunks_200), 3)
        for c in chunks_200:
            self.assertLessEqual(quran_bot.x_weighted_len(c), 200)
        chunks_201 = quran_bot.chunk_text(text, max_len=201, len_fn=quran_bot.x_weighted_len)
        self.assertEqual(len(chunks_201), 2)
        for c in chunks_201:
            self.assertLessEqual(quran_bot.x_weighted_len(c), 201)

    def test_main_missing_zernio_exits_nonzero_and_does_not_record_posted(self):
        with tempfile.TemporaryDirectory() as td:
            posted = os.path.join(td, "posted.json")
            state = os.path.join(td, "state.json")
            missing = os.path.join(td, "missing_zernio.json")
            with mock.patch.object(quran_bot, "POSTED_LOG", posted), \
                 mock.patch.object(quran_bot, "STATE_FILE", state), \
                 mock.patch.object(quran_bot, "ZERNIO_STATE", missing), \
                 mock.patch.object(sys, "argv", ["quran_bot.py", "--platforms", "threads"]), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    quran_bot.main()
            self.assertEqual(cm.exception.code, 1)
            self.assertFalse(os.path.exists(posted))

    def test_main_dry_run_missing_zernio_exits_zero(self):
        with tempfile.TemporaryDirectory() as td:
            posted = os.path.join(td, "posted.json")
            missing = os.path.join(td, "missing_zernio.json")
            buf = io.StringIO()
            with mock.patch.object(quran_bot, "POSTED_LOG", posted), \
                 mock.patch.object(quran_bot, "ZERNIO_STATE", missing), \
                 mock.patch.object(sys, "argv", ["quran_bot.py", "--platforms", "threads", "--dry-run"]), \
                 redirect_stdout(buf):
                quran_bot.main()
            self.assertIn("skipped (no zernio_state.json)", buf.getvalue())
            self.assertFalse(os.path.exists(posted))

    def test_main_records_posted_only_after_success(self):
        with tempfile.TemporaryDirectory() as td:
            posted = os.path.join(td, "posted.json")
            state = os.path.join(td, "state.json")
            fake_zernio = {"api_key": "k", "account_id": "a"}

            # Failure: bad response without post id -> no posted log, no state, exit 1
            with mock.patch.object(quran_bot, "POSTED_LOG", posted), \
                 mock.patch.object(quran_bot, "STATE_FILE", state), \
                 mock.patch.object(quran_bot, "load_zernio", return_value=fake_zernio), \
                 mock.patch.object(quran_bot, "post_threads", return_value=({"ok": True}, "single")), \
                 mock.patch.object(sys, "argv", ["quran_bot.py", "--platforms", "threads"]), \
                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    quran_bot.main()
            self.assertEqual(cm.exception.code, 1)
            self.assertFalse(os.path.exists(posted))
            self.assertFalse(os.path.exists(state))

            # Success: records both posted log and state, honors THREADS_HANDLE
            buf = io.StringIO()
            with mock.patch.object(quran_bot, "POSTED_LOG", posted), \
                 mock.patch.object(quran_bot, "STATE_FILE", state), \
                 mock.patch.object(quran_bot, "THREADS_HANDLE", "custom.handle"), \
                 mock.patch.object(quran_bot, "load_zernio", return_value=fake_zernio), \
                 mock.patch.object(quran_bot, "post_threads", return_value=({"post": {"_id": "p1"}}, "single")), \
                 mock.patch.object(sys, "argv", ["quran_bot.py", "--platforms", "threads"]), \
                 redirect_stdout(buf):
                quran_bot.main()
            self.assertIn("https://www.threads.net/@custom.handle", buf.getvalue())
            self.assertTrue(os.path.exists(posted))
            self.assertTrue(os.path.exists(state))
            with open(posted) as f:
                self.assertEqual(len(json.load(f)), 1)
            with open(state) as f:
                self.assertIn("threads_last_ok", json.load(f))

    def test_threads_handle_env_var_default_and_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("THREADS_HANDLE", None)
            mod = importlib.reload(quran_bot)
            self.assertEqual(mod.THREADS_HANDLE, "dailyquranic.verses")
        with mock.patch.dict(os.environ, {"THREADS_HANDLE": "@my.handle"}):
            mod = importlib.reload(quran_bot)
            self.assertEqual(mod.THREADS_HANDLE, "my.handle")
        importlib.reload(quran_bot)


class TestQuranRetry(unittest.TestCase):
    def test_parse_iso_aware_rejects_naive_and_invalid(self):
        self.assertIsNone(quran_retry._parse_iso_aware("2026-12-31T02:05:00"))
        self.assertIsNone(quran_retry._parse_iso_aware("not-a-date"))
        self.assertIsNone(quran_retry._parse_iso_aware(None))
        dt = quran_retry._parse_iso_aware("2026-12-31T02:05:00Z")
        self.assertIsNotNone(dt)
        self.assertIsNotNone(dt.tzinfo)

    def test_zernio_threads_posts_filters_and_sorts(self):
        seen_urls = []

        def fake_urlopen(req, timeout=45):
            seen_urls.append(req.full_url)
            return _FakeResp({
                "posts": [{
                    "_id": "post1",
                    "createdAt": "2026-12-31T02:01:00Z",
                    "status": "published",
                    "platforms": [{"platform": "threads", "accountId": {"_id": "acc/1"}, "status": "published"}],
                }]
            })

        with tempfile.TemporaryDirectory() as td:
            zstate = os.path.join(td, "zernio_state.json")
            with open(zstate, "w") as f:
                json.dump({"api_key": "k", "account_id": "acc/1"}, f)
            with mock.patch.object(quran_retry, "ZERNIO_STATE", zstate), \
                 mock.patch.object(quran_retry.urllib.request, "urlopen", side_effect=fake_urlopen):
                posts = quran_retry.zernio_threads_posts()

        self.assertEqual(len(seen_urls), 1)  # stopped early since < 100 posts
        self.assertIn("platform=threads", seen_urls[0])
        self.assertIn("accountId=acc%2F1", seen_urls[0])
        self.assertIn("sortBy=created-desc", seen_urls[0])
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][1], "post1")

    def test_verify_threads_on_zernio_tristate(self):
        slot = datetime(2026, 12, 31, 2, 0, tzinfo=SGT)
        with mock.patch.object(quran_retry, "zernio_threads_posts", return_value=None):
            self.assertIsNone(quran_retry.verify_threads_on_zernio(slot, {}))
        with mock.patch.object(quran_retry, "zernio_threads_posts", return_value=[]):
            self.assertIs(quran_retry.verify_threads_on_zernio(slot, {}), False)

        live_dt = datetime(2026, 12, 31, 2, 1, tzinfo=SGT).astimezone(timezone.utc)
        st = {"threads_last_ok": "2026-12-30T20:00:00"}  # naive timestamp must not crash
        with mock.patch.object(quran_retry, "zernio_threads_posts", return_value=[(live_dt, "p42", "published")]), \
             mock.patch.object(quran_retry, "save_state") as save_mock, \
             redirect_stdout(io.StringIO()):
            self.assertIs(quran_retry.verify_threads_on_zernio(slot, st), True)
        save_mock.assert_called_once()
        self.assertEqual(st["threads_reconciled_from_zernio"], "p42")

    def test_main_skips_retry_when_zernio_unreachable(self):
        with mock.patch.object(quran_retry, "load_state", return_value={}), \
             mock.patch.object(quran_retry, "zernio_threads_posts", return_value=None), \
             mock.patch.object(quran_retry.subprocess, "run") as run_mock, \
             mock.patch.object(sys, "argv", ["quran_retry.py", "--slot", "2"]), \
             redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                quran_retry.main()
        self.assertEqual(cm.exception.code, 1)
        run_mock.assert_not_called()

    def test_main_retries_when_confirmed_missing_and_handles_timeout(self):
        with mock.patch.object(quran_retry, "load_state", return_value={}), \
             mock.patch.object(quran_retry, "zernio_threads_posts", return_value=[]), \
             mock.patch.object(quran_retry.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(cmd="bot", timeout=240)), \
             mock.patch.object(sys, "argv", ["quran_retry.py", "--slot", "2"]), \
             redirect_stdout(buf := io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                quran_retry.main()
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("timed out", buf.getvalue())

    def test_naive_timestamp_does_not_crash_missing_platforms(self):
        slot = datetime(2026, 12, 31, 2, 0, tzinfo=SGT)
        with mock.patch.object(quran_retry, "zernio_threads_posts", return_value=[]):
            self.assertEqual(
                quran_retry.missing_platforms(2, {"threads_last_ok": "2026-12-31T02:05:00"}, slot),
                ["threads"],
            )


class TestVerifyQuranPool(unittest.TestCase):
    def test_certified_count_never_negative(self):
        pool_data = {
            "verses": [{
                "surah_num": 1,
                "surah_name": "Al-Faatiha",
                "ayah_num": 1,
                "arabic": "\u200bwrong",
                "translation": "wrong",
            }]
        }
        fake_ref = {
            "text_uthmani": "expected",
            "verse_key": "1:1",
            "verse_number": 1,
            "resource_id": 20,
            "translation": "expected",
        }
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            pool_path = os.path.join(td, "pool.json")
            with open(pool_path, "w") as f:
                json.dump(pool_data, f)
            with mock.patch.object(verify_quran_pool, "POOL_FILE", pool_path), \
                 mock.patch.object(verify_quran_pool, "fetch_verse", return_value=fake_ref), \
                 mock.patch.object(sys, "argv", ["verify_quran_pool.py", "--check", "--json"]), \
                 redirect_stdout(buf):
                rc = verify_quran_pool.main()
        self.assertEqual(rc, 1)
        report = json.loads(buf.getvalue())
        self.assertEqual(report["certified"], 0)
        self.assertGreaterEqual(len(report["fatal"]), 2)


if __name__ == "__main__":
    unittest.main()
