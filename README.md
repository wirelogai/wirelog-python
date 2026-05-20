# wirelog

[WireLog](https://wirelog.ai) analytics client for Python. **Zero dependencies** — stdlib only.

> **Release copy:** This repository is copied from [`clients/python`](https://github.com/wirelogai/wirelog/tree/main/clients/python) in the WireLog repository. Please open issues and pull requests there.

> Headless alternative to PostHog, Amplitude, and Mixpanel — designed for agents instead of dashboards.

## Install

```bash
pip install wirelog
```

## Quick Start

```python
from wirelog import WireLog

wl = WireLog(api_key="sk_your_secret_key", host="https://wirelog.example.com")

# Track an event (non-blocking, batched automatically)
wl.track("signup", user_id="u_123", event_properties={"plan": "free"})

# Query analytics (returns Markdown by default)
result = wl.query("signup | last 7d | count by day")
print(result)

# Identify a user (bind device → user, set profile)
wl.identify("alice@example.com", device_id="dev_abc", user_properties={"plan": "pro"})

# Flush remaining events on shutdown
wl.close()
```

## Choices

The Python SDK runs lightweight experiments with local `choice()` assignment and
no per-choice network call. Exposure events go through the same `track()` path,
queue, and rate limiter.

```python
wl = WireLog(api_key="sk_...", host="https://wirelog.example.com", environment="production")
wl.identify("u_123")

h1 = wl.choice(
    "landing_h1",
    [
        {"key": "welcome", "value": "landing.h1.welcome"},
        {"key": "best", "value": "landing.h1.best"},
    ],
)
assignment = wl.assignment(
    "checkout_cta",
    [
        {"key": "control", "value": "Start free", "weight": 50},
        {"key": "direct", "value": "Build now", "weight": 50},
    ],
)

print(h1, assignment["variant_key"])
```

Use `wl.assignment(..., expose=False)` when you need the full decision packet
without logging `wirelog.exposure`. Use `wl.visitor()` before `choice()` for
anonymous visitor-level assignment, or pass `subject={"account_id": "acct_123"}`
with `unit="account_id"` for account-level assignment.

For internationalization, keep variant `key` stable and use `value` for the
translation key or localized payload. Generated `choice_version` ignores
`value`, so translation edits do not rebucket users while keys and weights are
unchanged. Set `choice_seed="proj_..."` on `WireLog(...)` to preserve assignment
across API key rotation.

## Design Principles

This client is designed to **never break your application**:

- **Non-blocking by default**: `track()` buffers events and returns immediately
- **Automatic batching**: Events are sent in batches (default 10 per batch, or every 2 seconds)
- **Bounded memory**: Queue capped at 10,000 events — oldest events are dropped when full
- **Retry with backoff**: Transient failures (429, 5xx) are retried up to 3 times
- **Graceful shutdown**: `close()` flushes remaining events; also works as a context manager
- **Your key stays with your server**: Redirects are never followed; one is an error that asks for the final address
- **Background thread**: Flush worker is a daemon thread — won't block process exit

## Context Manager

```python
with WireLog(api_key="sk_...", host="https://wirelog.example.com") as wl:
    wl.track("signup", user_id="u_123")
# Events are flushed automatically on exit
```

## Configuration

```python
wl = WireLog(
    api_key="sk_...",              # Falls back to WIRELOG_API_KEY env var
    host="https://wirelog.example.com",  # Required: your server. Falls back to WIRELOG_HOST
    timeout=30,                    # HTTP timeout in seconds
    flush_interval=2.0,            # Seconds between auto-flushes (0 = sync mode)
    batch_size=10,                 # Max events per batch
    queue_size=10000,              # Max buffered events
    on_error=lambda e: print(e),   # Background error callback
    disabled=False,                # True = track() is a no-op
    environment="production",      # Choice exposure environment label
    choice_seed="proj_...",        # Stable choice seed; defaults to api_key
)
```

## Synchronous Mode

Set `flush_interval=0` to send each `track()` call immediately (blocking):

```python
wl = WireLog(api_key="sk_...", host="https://wirelog.example.com", flush_interval=0)
result = wl.track("signup", user_id="u_123")  # blocks, returns {"accepted": 1}
```

## API

### `wl.track(event_type, *, user_id, device_id, session_id, event_properties, user_properties, insert_id, origin, client_originated)`

Track a single event. Auto-generates `insert_id` and `time` if not provided.

### `wl.track_batch(events, *, origin=None, client_originated=None)`

Track multiple events in one request (up to 2000). Always sends immediately.

### `wl.query(q, *, format="llm", limit=100, offset=0)`

Run a pipe DSL query. Format: `"llm"` (Markdown), `"json"`, or `"csv"`.

### `wl.identify(user_id, *, device_id, user_properties, user_property_ops)`

Bind a device to a user and/or update profile properties.

### `wl.visitor(device_id=None)`

Use an anonymous visitor as the default assignment unit for subsequent
`choice()` calls.

### `wl.choice(choice_key, variants, **options)`

Resolve a local choice and return only the selected value. Variants can be raw
values or objects with `key`, `value`, and `weight`.

### `wl.assignment(choice_key, variants, **options)`

Resolve a local choice and return the full assignment packet. Options include
`subject`, `unit`, `seed`, `choice_seed`, `version`, `salt`, `weights`,
`allocation`, `fallback`, `expose`, and `environment`.

### `wl.expose(assignment, subject)` / `wl.choice_stats()`

Log a previously returned assignment and inspect choice exposure counters.

### `wl.flush(timeout=30.0)`

Send all buffered events, waiting at most `timeout` seconds. Returns whether they all left the buffer in time. An event that the server refuses leaves it too, and `on_error` hears about it.

### `wl.close()`

Flush remaining events and stop the background thread. Waits at most 10 seconds. Idempotent.

## Zero Dependencies

This library uses only the Python standard library (`urllib.request`, `json`, `threading`, `time`, `uuid`, `os`). No `requests`, no `httpx`, no `urllib3`. It works out of the box on any Python 3.9+ installation.

## Learn More

- [WireLog](https://wirelog.ai) — headless analytics for agents and LLMs
- [Coming from PostHog, Amplitude, or Mixpanel](https://docs.wirelog.ai/guides/migration/)
- [Query language docs](https://docs.wirelog.ai/query-language/overview/)
- [API reference](https://docs.wirelog.ai/reference/api/)
