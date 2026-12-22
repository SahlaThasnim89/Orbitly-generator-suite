"""Simple in-memory sliding-window rate limiter (single-process).

For multi-worker/multi-replica deployments, swap the backing store for Redis.
Limits are configurable via environment variables.
"""

import os
import threading
import time

_lock = threading.Lock()
_hits = {}


def _env_limit(name, default):
    try:
        return max(int(os.environ.get(name, default)), 1)
    except (TypeError, ValueError):
        return default


def allow(key, env_name, default_limit, window_seconds):
    """Record a hit for key; return False when the limit for the window is exceeded."""
    limit = _env_limit(env_name, default_limit)
    now = time.monotonic()
    cutoff = now - window_seconds
    with _lock:
        bucket = _hits.setdefault(key, [])
        while bucket and bucket[0] < cutoff:
            bucket.pop(0)
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True


def allow_auth(ip):
    return allow(f"auth:{ip}", "AUTH_RATE_LIMIT_PER_MINUTE", 60, 60)


def allow_chat(user_id):
    if not allow(f"chat:{user_id}", "CHAT_RATE_LIMIT_PER_MINUTE", 60, 60):
        return False
    if not allow(f"daily-chat:{user_id}", "DAILY_CHAT_LIMIT", 1000, 86400):
        return False
    return True


def allow_upload(user_id):
    return allow(f"upload:{user_id}", "UPLOAD_RATE_LIMIT_PER_HOUR", 30, 3600)


def reset():
    with _lock:
        _hits.clear()
