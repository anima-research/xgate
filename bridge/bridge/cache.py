"""Read-through cache policy and the live refresh used by both on-demand reads
and the background poller.

Cache-first by default. Live X API fetch happens ONLY when all hold:
  - the caller asked for it (cache miss, fresh=True, or a forced poll), AND
  - config.ALLOW_FETCH is set, AND
  - a bearer is configured.
Otherwise reads are served purely from cache and cost nothing. Negative-cached
resources short-circuit so we never re-pay to rediscover an absence.

Freshness tiers (DESIGN.md):
  - immutable tweet content: cached forever
  - mutable metrics: METRICS_TTL on the per-tweet resource key
  - collections (timeline/search/thread): membership + cursor with COLLECTION_TTL
"""

from __future__ import annotations

import contextlib
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import config
from .db import BudgetExceededError, Repo, connect
from .ingest import ingest_lookup, ingest_page


def _rfc3339(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_resource_key(resource_key: str) -> tuple[str, str]:
    """'timeline:repligate' -> ('timeline', 'repligate'). Value may contain ':'."""
    kind, _, value = resource_key.partition(":")
    return kind, value


def normalize_resource_key(resource_key: str) -> str:
    """Canonicalize resource keys to avoid case/whitespace cache misses & duplicates."""
    kind, value = parse_resource_key(resource_key)
    if kind in ("timeline", "mentions", "user"):
        return f"{kind}:{value.strip().lstrip('@').lower()}"
    if kind == "search":
        return f"search:{value.strip()}"
    if kind in ("tweet", "thread"):
        return f"{kind}:{value.strip()}"
    return resource_key


class Cache:
    def __init__(self, repo: Optional[Repo] = None):
        self.repo = repo or Repo()
        self._client = None
        # Refcounted per-resource locks serialize concurrent refreshes for the same
        # key and automatically evict idle entries so unbounded search queries
        # never leak memory.
        self._locks: dict[str, list] = {}
        self._locks_guard = threading.Lock()

    @contextlib.contextmanager
    def _hold_resource_lock(self, key: str):
        with self._locks_guard:
            entry = self._locks.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._locks[key] = entry
            entry[1] += 1
            lk = entry[0]
        try:
            with lk:
                yield
        finally:
            with self._locks_guard:
                entry[1] -= 1
                if entry[1] == 0 and self._locks.get(key) is entry:
                    del self._locks[key]

    def _maybe_client(self):
        # Global money-safety (ALLOW_FETCH + bearer) AND the current caller's
        # per-token spend permission (owner/poller = allowed; cache-only token =
        # denied → returns None, so the call is served purely from cache).
        if not (config.ALLOW_FETCH and config.BEARER and config.request_allows_spend()):
            return None
        if self._client is None:
            from .xapi import XClient
            self._client = XClient(config.BEARER, self.repo)
        return self._client

    # ----- single tweet -----

    def get_tweet(self, tweet_id: str, fresh: bool = False) -> Optional[dict]:
        tid = tweet_id.strip()
        key = f"tweet:{tid}"
        cached = self.repo.get_tweet(tid)
        if cached and not fresh:
            return cached
        if self.repo.negative(key) and not fresh:
            return None
        client = self._maybe_client()
        if client is None:
            return cached
        from .xapi import XApiError
        try:
            result = client.lookup_tweets([tid])
        except BudgetExceededError:
            return cached
        except XApiError as e:
            if e.status in (403, 404):
                self.repo.mark_negative(key, {403: "protected", 404: "notfound"}.get(e.status, "error"))
            return cached
        if not result.get("tweets"):
            self.repo.mark_negative(key, "notfound")
            return cached
        con = connect(self.repo.db_path)
        try:
            ingest_lookup(con, result, source="x_bridge_readthrough")
        finally:
            con.close()
        self.repo.mark_fresh(key, "tweet", config.METRICS_TTL)
        return self.repo.get_tweet(tid)

    # ----- user profile -----

    def get_user(self, handle_or_id: str, fresh: bool = False) -> Optional[dict]:
        norm = handle_or_id.strip().lstrip("@")
        neg_key = f"user:{norm.lower()}"
        stored = self.repo.get_stored_user(norm)
        if stored and not fresh:
            return _shape_user(stored)
        if self.repo.negative(neg_key) and not fresh:
            return self.repo.get_user(norm)
        client = self._maybe_client()
        if client is not None:
            from .xapi import XApiError
            try:
                profile = client.user_by_username(norm)
                if profile:
                    self.repo.upsert_user(profile)
                    return _shape_user(self.repo.get_stored_user(profile.get("username") or norm))
                self.repo.mark_negative(neg_key, "notfound")
            except BudgetExceededError:
                pass
            except XApiError as e:
                if e.status in (403, 404):
                    self.repo.mark_negative(neg_key, {403: "protected", 404: "notfound"}.get(e.status, "error"))
        # Fall back to the cache-derived profile.
        return stored and _shape_user(stored) or self.repo.get_user(norm)

    # ----- collections (read-through) -----

    def timeline(self, handle_or_id: str, limit: int = 50, fresh: bool = False,
                 before: str = None, since: str = None) -> list[dict]:
        h = handle_or_id.strip().lstrip("@")
        author_id = h if h.isdigit() else self.repo.resolve_handle(h)
        key = f"timeline:{author_id or h.lower()}"
        # A range query (before/since given) is served purely from cache — never
        # trigger a live fetch for historical browsing.
        is_range = before is not None or since is not None
        if not is_range and (fresh or not self.repo.is_fresh(key)) and self._maybe_client():
            self.refresh(key, force=fresh)
        return self.repo.get_timeline(handle_or_id, limit=limit, before=before, since=since)

    def search(self, query: str = None, limit: int = 50, fresh: bool = False,
               author: str = None, since: str = None, until: str = None,
               tier: str = None) -> list[dict]:
        # Live read-through only for a plain recent text search; filtered/range
        # queries (or query-less filters) are served from cache, no spend.
        norm_q = query.strip() if query else None
        filtered = any((author, since, until, tier)) or not norm_q
        key = f"search:{norm_q}" if norm_q else ""
        if norm_q and not filtered and (fresh or not self.repo.is_fresh(key)) and self._maybe_client():
            self.refresh(key, force=fresh)
        return self.repo.search(norm_q, limit=limit, author=author, since=since, until=until, tier=tier)

    # ----- the shared live refresh (poller + on-demand) -----

    def refresh(self, resource_key: str, force: bool = False) -> list[dict]:
        """Fetch new items for a resource, ingest them, and return the tweets
        that were NEW to the cache (normalized). No-op (──[]) when fetching is
        disabled, the resource is still fresh (and not forced), or unsupported.
        """
        client = self._maybe_client()
        if client is None:
            return []
        canonical_key = normalize_resource_key(resource_key)
        # Serialize per resource; re-check freshness *under* the lock so a
        # concurrent refresh that just completed short-circuits this one.
        with self._hold_resource_lock(canonical_key):
            if not force and self.repo.is_fresh(canonical_key):
                return []
            kind, value = parse_resource_key(canonical_key)
            if kind in ("timeline", "mentions"):
                return self._refresh_timeline(canonical_key, value, mentions=(kind == "mentions"))
            if kind == "search":
                return self._refresh_search(canonical_key, value)
            if kind == "thread":
                return self._refresh_search(canonical_key, f"conversation_id:{value}")
            return []

    def _refresh_timeline(self, key: str, value: str, mentions: bool = False) -> list[dict]:
        from .xapi import XApiError
        client = self._maybe_client()
        if client is None:
            return []
        h = value.strip().lstrip("@")
        author_id = h if h.isdigit() else self.repo.resolve_handle(h)
        if not author_id:
            # Resolve the id via a live profile lookup (and cache the profile).
            try:
                profile = client.user_by_username(h)
                if profile:
                    self.repo.upsert_user(profile)
                    author_id = profile.get("id")
            except (XApiError, BudgetExceededError):
                return []
        if not author_id:
            return []
        if mentions:
            # /users/:id/mentions needs user-context OAuth — out of scope here.
            return []
        last = self.repo.max_created_at(author_id, h)
        start = last if last else _rfc3339(datetime.now(timezone.utc) - timedelta(days=30))
        start = start.replace("+00:00", "Z")
        end = _rfc3339(datetime.now(timezone.utc) - timedelta(seconds=30))
        try:
            page, _next = client.user_timeline(author_id, start, end)
        except BudgetExceededError:
            return []
        except XApiError:
            self.repo.mark_fresh(key, "timeline", 300)  # back off briefly
            return []
        con = connect(self.repo.db_path)
        try:
            new_ids = ingest_page(con, page, source="x_bridge_poll")
        finally:
            con.close()
        newest = page.get("meta", {}).get("newest_id")
        self.repo.mark_fresh(key, "timeline", config.COLLECTION_TTL, cursor=newest)
        # Also mark the resolved author_id key fresh so a subsequent lookup by handle
        # (which now resolves author_id from cache) hits cache instead of double-fetching.
        id_key = f"timeline:{author_id}"
        if id_key != key:
            self.repo.mark_fresh(id_key, "timeline", config.COLLECTION_TTL, cursor=newest)
        return [t for t in (self.repo.get_tweet(i) for i in new_ids) if t]

    def _refresh_search(self, key: str, query: str) -> list[dict]:
        from .xapi import XApiError
        client = self._maybe_client()
        if client is None:
            return []
        try:
            page, _next = client.search_recent(query, max_results=100)
        except BudgetExceededError:
            return []
        except XApiError:
            # Recent search may be unavailable on this API tier — back off, don't loop.
            self.repo.mark_fresh(key, "search", 600)
            return []
        con = connect(self.repo.db_path)
        try:
            new_ids = ingest_page(con, page, source="x_bridge_search")
        finally:
            con.close()
        self.repo.mark_fresh(key, "search", config.COLLECTION_TTL,
                             cursor=page.get("meta", {}).get("newest_id"))
        return [t for t in (self.repo.get_tweet(i) for i in new_ids) if t]


def _shape_user(row: Optional[dict]) -> Optional[dict]:
    if not row:
        return None
    if "followers" in row:  # stored API profile
        return {
            "author_id": row.get("author_id"),
            "handle": row.get("handle"),
            "name": row.get("name"),
            "description": row.get("description"),
            "followers": row.get("followers"),
            "following": row.get("following"),
            "tweet_count": row.get("tweet_count"),
            "created_at": row.get("created_at"),
            "verified": bool(row.get("verified")),
            "location": row.get("location"),
            "url": row.get("url"),
            "fetched_at": row.get("fetched_at"),
            "source": "x-api",
        }
    return row
