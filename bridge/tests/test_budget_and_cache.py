"""Unit tests for SQLite budget ceiling atomicity, busy_timeout/WAL, and cache TTL/eviction.

Self-contained (uses temp SQLite DBs, no network, stdlib unittest only).
Run with:
    cd bridge && python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import math
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BRIDGE_ROOT = Path(__file__).resolve().parent.parent
if str(BRIDGE_ROOT) not in sys.path:
    sys.path.insert(0, str(BRIDGE_ROOT))

from bridge import config  # noqa: E402
from bridge.cache import Cache, normalize_resource_key  # noqa: E402
from bridge.db import BudgetExceededError, Repo, connect  # noqa: E402
from bridge.xapi import XApiError  # noqa: E402

SCHEMA_PATH = BRIDGE_ROOT / "schema.sql"


def _init_test_db(path: Path) -> None:
    con = sqlite3.connect(str(path))
    con.executescript(
        """
        CREATE TABLE tweets (
            tweet_id TEXT PRIMARY KEY,
            author_id TEXT,
            author_username TEXT,
            full_text TEXT,
            created_at TEXT,
            reply_to_tweet_id TEXT,
            reply_to_username TEXT,
            conversation_id TEXT,
            retweet_count INTEGER,
            favorite_count INTEGER,
            source TEXT,
            quoted_tweet_id TEXT,
            reply_to_user_id TEXT,
            tier TEXT
        );
        CREATE VIRTUAL TABLE tweets_fts USING fts5(tweet_id UNINDEXED, full_text);
        CREATE TABLE media (
            media_id TEXT,
            tweet_id TEXT,
            media_url TEXT,
            media_type TEXT,
            width INTEGER,
            height INTEGER,
            transcription TEXT,
            source TEXT,
            alt_text TEXT,
            PRIMARY KEY (media_id, tweet_id)
        );
        CREATE VIRTUAL TABLE media_fts USING fts5(media_id UNINDEXED, tweet_id UNINDEXED, transcription, alt_text);
        CREATE TABLE tweet_urls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tweet_id TEXT,
            url TEXT,
            expanded_url TEXT
        );
        """
    )
    con.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    con.commit()
    con.close()


def _cost_call(cost_usd: float, *, actor: str = "tester", endpoint: str = "/tweets") -> dict:
    return {
        "endpoint": endpoint,
        "kind": "lookup",
        "status": 200,
        "resources": {"posts_data": 1, "posts_includes": 0, "users": 0, "media": 0},
        "cost_usd": cost_usd,
        "actor": actor,
    }


class BudgetAtomicityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "cache.db"
        _init_test_db(self.db_path)
        self.repo = Repo(self.db_path, busy_timeout_ms=5000)

    def tearDown(self):
        self.tmp.cleanup()

    def test_exact_ceiling_boundary_and_ieee754_precision(self):
        # 0.1 + 0.1 + 0.1 == 0.30000000000000004 in binary float; must still fit $0.30 cap
        for _ in range(3):
            self.assertTrue(self.repo.record_cost_if_within_budget(_cost_call(0.10), ceiling_usd=0.30))
        # Even $0.0001 past $0.30 must be rejected
        self.assertFalse(self.repo.record_cost_if_within_budget(_cost_call(0.0001), ceiling_usd=0.30))
        # A $0.00 call at exact ceiling is allowed
        self.assertTrue(self.repo.record_cost_if_within_budget(_cost_call(0.0), ceiling_usd=0.30))

        b = self.repo.budget()
        self.assertEqual(b["calls"], 4)
        self.assertAlmostEqual(b["total_usd"], 0.30, places=6)

    def test_zero_ceiling_blocks_any_positive_spend(self):
        self.assertTrue(self.repo.record_cost_if_within_budget(_cost_call(0.0), ceiling_usd=0.0))
        self.assertFalse(self.repo.record_cost_if_within_budget(_cost_call(0.001), ceiling_usd=0.0))
        self.assertEqual(self.repo.budget()["calls"], 1)

    def test_spend_within_budget_raises_and_rolls_back(self):
        res = self.repo.spend_within_budget(_cost_call(0.40), ceiling_usd=0.50)
        self.assertAlmostEqual(res["spent_usd"], 0.40, places=6)
        self.assertAlmostEqual(res["remaining_usd"], 0.10, places=6)

        with self.assertRaises(BudgetExceededError) as ctx:
            self.repo.spend_within_budget(_cost_call(0.20), ceiling_usd=0.50)
        self.assertAlmostEqual(ctx.exception.spent_usd, 0.40, places=6)
        self.assertAlmostEqual(ctx.exception.requested_usd, 0.20, places=6)
        self.assertAlmostEqual(ctx.exception.ceiling_usd, 0.50, places=6)

        # Ledger unchanged after rollback
        self.assertEqual(self.repo.budget()["calls"], 1)
        self.assertAlmostEqual(self.repo.budget()["total_usd"], 0.40, places=6)

    def test_rejects_negative_nan_inf_and_invalid_cost_values(self):
        for bad in (-0.01, -100, float("nan"), float("inf"), float("-inf"), True, "0.05", None):
            with self.assertRaises(ValueError, msg=f"expected ValueError for cost_usd={bad!r}"):
                self.repo.record_cost(_cost_call(bad))
            with self.assertRaises(ValueError, msg=f"expected ValueError for cost_usd={bad!r}"):
                self.repo.record_cost_if_within_budget(_cost_call(bad), ceiling_usd=10.0)

        for bad_ceiling in (-1.0, math.nan, math.inf, False, "1.0"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for ceiling={bad_ceiling!r}"):
                self.repo.record_cost_if_within_budget(_cost_call(0.01), ceiling_usd=bad_ceiling)

        # Negative resource counts are also rejected
        bad_res = _cost_call(0.01)
        bad_res["resources"]["posts_data"] = -5
        with self.assertRaises(ValueError):
            self.repo.record_cost(bad_res)

        self.assertEqual(self.repo.budget()["calls"], 0)

    def test_concurrent_atomic_spend_never_exceeds_ceiling(self):
        # 20 concurrent threads racing to spend $0.10 each against a $0.50 cap.
        # Under BEGIN IMMEDIATE, exactly 5 must succeed and 15 must be rejected.
        n_threads = 20
        ceiling = 0.50
        per_call = 0.10
        barrier = threading.Barrier(n_threads)
        results: list[bool] = []
        errors: list[Exception] = []
        lock = threading.Lock()

        def worker(idx: int):
            try:
                barrier.wait(timeout=5)
                ok = self.repo.record_cost_if_within_budget(
                    _cost_call(per_call, actor=f"bot-{idx % 4}"),
                    ceiling_usd=ceiling,
                )
                with lock:
                    results.append(ok)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [], f"unexpected errors under concurrency: {errors}")
        self.assertEqual(len(results), n_threads)
        self.assertEqual(sum(1 for r in results if r), 5)
        self.assertEqual(sum(1 for r in results if not r), 15)

        b = self.repo.budget(by_actor=True)
        self.assertEqual(b["calls"], 5)
        self.assertAlmostEqual(b["total_usd"], 0.50, places=6)
        self.assertEqual(sum(r["calls"] for r in b["by_actor"]), 5)


class SqliteWalAndBusyTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "wal.db"
        _init_test_db(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_connect_configures_wal_busy_timeout_and_foreign_keys(self):
        con = connect(self.db_path, busy_timeout_ms=2345)
        try:
            jm = con.execute("PRAGMA journal_mode").fetchone()[0]
            bt = con.execute("PRAGMA busy_timeout").fetchone()[0]
            fk = con.execute("PRAGMA foreign_keys").fetchone()[0]
            self.assertEqual(jm.lower(), "wal")
            self.assertEqual(bt, 2345)
            self.assertEqual(fk, 1)
        finally:
            con.close()

    def test_busy_timeout_waits_for_writer_and_persists_across_repo_instances(self):
        repo = Repo(self.db_path, busy_timeout_ms=3000)

        # Hold an exclusive write lock briefly on a separate thread's connection
        locked = threading.Event()

        def hold_lock():
            blocker = connect(self.db_path, busy_timeout_ms=3000, isolation_level=None)
            try:
                blocker.execute("BEGIN IMMEDIATE")
                blocker.execute(
                    "INSERT INTO api_cost_ledger (ts, endpoint, kind, status, cost_usd, actor) "
                    "VALUES ('2026-01-01T00:00:00.000000Z', '/tweets', 'lookup', 200, 0.25, 'holder')"
                )
                locked.set()
                time.sleep(0.15)
                blocker.execute("COMMIT")
            finally:
                blocker.close()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        try:
            self.assertTrue(locked.wait(timeout=5))
            # Must wait for holder to commit rather than failing immediately
            ok = repo.record_cost_if_within_budget(_cost_call(0.25, actor="waiter"), ceiling_usd=0.50)
            self.assertTrue(ok)
        finally:
            holder.join(timeout=5)

        # Fresh Repo instance sees both persisted writes
        repo2 = Repo(self.db_path)
        b = repo2.budget(by_actor=True)
        self.assertEqual(b["calls"], 2)
        self.assertAlmostEqual(b["total_usd"], 0.50, places=6)

    def test_short_busy_timeout_fails_cleanly_without_corrupting_db(self):
        blocker = connect(self.db_path, busy_timeout_ms=2000, isolation_level=None)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            fast_fail_repo = Repo(self.db_path, busy_timeout_ms=50)
            with self.assertRaises(sqlite3.OperationalError):
                fast_fail_repo.record_cost_if_within_budget(_cost_call(0.05), ceiling_usd=1.0)
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()

        # Subsequent write succeeds cleanly
        ok_repo = Repo(self.db_path, busy_timeout_ms=2000)
        self.assertTrue(ok_repo.record_cost_if_within_budget(_cost_call(0.05), ceiling_usd=1.0))
        self.assertEqual(ok_repo.budget()["calls"], 1)


class CacheTtlEvictionAndKeysTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "cache.db"
        _init_test_db(self.db_path)
        self.repo = Repo(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_iso_timestamp_microsecond_boundary_comparison(self):
        # Regression: '2026-12-04T20:00:00Z' > '2026-12-04T20:00:00.500000Z' lexicographically
        # because 'Z' (90) > '.' (46), even though .000000 is EARLIER than .500000!
        con = self.repo._con()
        try:
            con.execute(
                "INSERT INTO resource_freshness (resource_key, kind, last_fetched, cursor, expires_at) "
                "VALUES ('timeline:exact', 'timeline', '2026-12-04T19:00:00Z', NULL, '2026-12-04T20:00:00Z')"
            )
            con.execute(
                "INSERT INTO negative_cache (resource_key, reason, seen_at, expires_at) "
                "VALUES ('tweet:exact', 'notfound', '2026-12-04T19:00:00Z', '2026-12-04T20:00:00Z')"
            )
            con.commit()
        finally:
            con.close()

        now_after = datetime(2026, 12, 4, 20, 0, 0, 500_000, tzinfo=timezone.utc)
        now_before = datetime(2026, 12, 4, 19, 59, 59, 500_000, tzinfo=timezone.utc)

        with mock.patch("bridge.db._utcnow", return_value=now_after):
            self.assertFalse(self.repo.is_fresh("timeline:exact"))
            self.assertIsNone(self.repo.negative("tweet:exact"))

        with mock.patch("bridge.db._utcnow", return_value=now_before):
            self.assertTrue(self.repo.is_fresh("timeline:exact"))
            self.assertEqual(self.repo.negative("tweet:exact"), "notfound")

    def test_zero_and_negative_ttl_expire_immediately_and_purge_evicts_only_expired(self):
        self.repo.mark_fresh("search:expired", "search", ttl=0)
        self.repo.mark_fresh("search:neg_ttl", "search", ttl=-10)
        self.repo.mark_fresh("search:live", "search", ttl=600)

        self.repo.mark_negative("tweet:expired", "notfound", ttl=0)
        self.repo.mark_negative("tweet:live", "protected", ttl=600)

        self.assertFalse(self.repo.is_fresh("search:expired"))
        self.assertFalse(self.repo.is_fresh("search:neg_ttl"))
        self.assertTrue(self.repo.is_fresh("search:live"))
        self.assertIsNone(self.repo.negative("tweet:expired"))
        self.assertEqual(self.repo.negative("tweet:live"), "protected")

        evicted = self.repo.purge_expired()
        self.assertEqual(evicted["resource_freshness"], 2)
        self.assertEqual(evicted["negative_cache"], 1)

        # Live entries survived purge
        self.assertTrue(self.repo.is_fresh("search:live"))
        self.assertEqual(self.repo.negative("tweet:live"), "protected")

        # Purging at a future timestamp evicts remaining rows
        future = datetime.now(timezone.utc) + timedelta(seconds=1200)
        evicted2 = self.repo.purge_expired(now=future)
        self.assertEqual(evicted2["resource_freshness"], 1)
        self.assertEqual(evicted2["negative_cache"], 1)

    def test_resource_lock_table_evicts_idle_locks_without_breaking_concurrency(self):
        class StubCache(Cache):
            def __init__(self, repo):
                super().__init__(repo)
                self.fetches = 0

            def _maybe_client(self):
                return object()

            def _refresh_search(self, key, query):
                self.fetches += 1
                time.sleep(0.05)
                self.repo.mark_fresh(key, "search", 600)
                return []

        c = StubCache(self.repo)
        # Concurrent calls on same key (with whitespace variant) serialize to 1 fetch
        barrier = threading.Barrier(4)
        threads = [
            threading.Thread(
                target=lambda q=q: (barrier.wait(timeout=5), c.refresh(q)),
            )
            for q in ("search:alpha", "search:  alpha  ", "search:alpha", "search:alpha ")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        self.assertEqual(c.fetches, 1)
        self.assertEqual(len(c._locks), 0, "idle per-resource locks must be evicted")

        # Refreshing many distinct keys leaves zero leaked locks
        for i in range(40):
            c.refresh(f"search:q{i}")
        self.assertEqual(len(c._locks), 0)

    def test_timeline_alias_key_avoids_double_fetch_and_budget_exceeded_does_not_negcache(self):
        class FakeClient:
            def __init__(self):
                self.timeline_calls = 0
                self.user_calls = 0

            def user_by_username(self, handle):
                self.user_calls += 1
                if handle == "ghost":
                    raise XApiError(404, "not found")
                return {"id": "42", "username": "alice", "name": "Alice"}

            def user_timeline(self, uid, start, end):
                self.timeline_calls += 1
                return (
                    {
                        "data": [
                            {
                                "id": "1001",
                                "author_id": "42",
                                "text": "hello world",
                                "created_at": "2026-01-01T00:00:00Z",
                                "conversation_id": "1001",
                            }
                        ],
                        "includes": {"users": [{"id": "42", "username": "alice"}]},
                        "meta": {"newest_id": "1001"},
                    },
                    None,
                )

            def lookup_tweets(self, ids):
                raise BudgetExceededError(1.0, 0.005, 1.0)

        fake = FakeClient()
        c = Cache(self.repo)
        c._client = fake

        with mock.patch.object(config, "ALLOW_FETCH", True), \
             mock.patch.object(config, "BEARER", "fake-bearer"):
            # First timeline call by @Alice resolves author_id=42 and marks BOTH keys fresh
            tl1 = c.timeline("@Alice")
            self.assertEqual(len(tl1), 1)
            self.assertEqual(fake.timeline_calls, 1)

            # Second call by lowercase handle (now resolves author_id=42) must HIT cache!
            tl2 = c.timeline("alice")
            self.assertEqual(len(tl2), 1)
            self.assertEqual(fake.timeline_calls, 1)

            # Third call by numeric id also hits cache
            tl3 = c.timeline("42")
            self.assertEqual(len(tl3), 1)
            self.assertEqual(fake.timeline_calls, 1)

            # Nonexistent user is negative-cached on 404 (only 1 API call across 2 lookups)
            self.assertIsNone(c.get_user("ghost"))
            self.assertIsNone(c.get_user("@GHOST"))
            self.assertEqual(fake.user_calls, 2)  # 1 for alice + 1 for ghost (not 3!)

            # BudgetExceededError on get_tweet must NOT negative-cache the tweet
            self.assertIsNone(c.get_tweet("999999"))
            self.assertIsNone(self.repo.negative("tweet:999999"))

    def test_normalize_resource_key_canonicalizes_handles_and_search(self):
        self.assertEqual(normalize_resource_key("timeline:@Alice"), "timeline:alice")
        self.assertEqual(normalize_resource_key("user:  @Bob "), "user:bob")
        self.assertEqual(normalize_resource_key("search:  foo:bar  "), "search:foo:bar")
        self.assertEqual(normalize_resource_key("tweet: 12345 "), "tweet:12345")


if __name__ == "__main__":
    unittest.main()
