"""Unit tests for never429's core logic. Run: pytest -q"""

import asyncio
import json
import sys
import os
from datetime import datetime, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import config as gw_config
import gateway as gw
from gateway import GatewayConfig, ProviderSpec
from fakes import FakeCache, FakeUsage, make_http_post, chat_response

BODY = {"model": "default", "messages": [{"role": "user", "content": "hi"}]}


def make_config(names=("groq", "gemini", "cerebras"), caps=None,
                cache_ttl=3600):
    chain = [ProviderSpec(n, f"https://{n}.test", f"key-{n}", f"model-{n}")
             for n in names]
    return GatewayConfig(chain=chain, cache_ttl=cache_ttl, daily_caps=caps or {})


def run(coro):
    return asyncio.run(coro)


def router(responses):
    """Map hostname -> httpx.Response (or list of them, popped in order)."""
    def handler(request):
        host = request.url.host.split(".")[0]
        value = responses[host]
        if isinstance(value, list):
            return value.pop(0)
        return value
    return handler


def ok_json(host="x"):
    return httpx.Response(200, json=chat_response(host))


def test_first_provider_success():
    cfg = make_config()
    post = make_http_post(router({"groq": ok_json("groq")}))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post,
                               cache=FakeCache()))
    assert reply.status == 200
    assert reply.provider == "groq"
    assert reply.headers["x-never429-cache"] == "miss"
    assert json.loads(reply.body)["model"] == "groq"


def test_429_fails_over_to_second_provider():
    cfg = make_config()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={"error": "rate limited"}),
        "gemini": ok_json("gemini"),
    }))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post,
                               cache=FakeCache()))
    assert reply.status == 200
    assert reply.provider == "gemini"
    assert reply.attempts[0] == {"provider": "groq", "outcome": "http_429"}
    assert reply.attempts[-1]["outcome"] == "ok"


def test_bad_key_401_also_fails_over():
    cfg = make_config(names=("groq", "gemini"))
    post = make_http_post(router({
        "groq": httpx.Response(401, json={"error": "bad key"}),
        "gemini": ok_json(),
    }))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post))
    assert reply.status == 200


def test_client_error_400_does_not_fail_over():
    cfg = make_config()
    post = make_http_post(router({
        "groq": httpx.Response(400, json={"error": "bad request"}),
    }))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post))
    assert reply.status == 400  # returned as-is, gemini never tried
    assert reply.provider == "groq"


def test_network_error_fails_over():
    def handler(request):
        if request.url.host.startswith("groq"):
            raise httpx.ConnectError("boom", request=request)
        return ok_json("gemini")
    cfg = make_config()
    reply = run(gw.handle_chat(BODY, config=cfg,
                               http_post=make_http_post(handler)))
    assert reply.status == 200
    assert reply.provider == "gemini"
    assert reply.attempts[0]["outcome"].startswith("error:")


def test_all_providers_fail_returns_503_with_attempts():
    cfg = make_config()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={}),
        "gemini": httpx.Response(503, json={}),
        "cerebras": httpx.Response(500, json={}),
    }))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post))
    assert reply.status == 503
    error = json.loads(reply.body)["error"]
    assert len(error["attempts"]) == 3
    assert "x-never429-attempts" in reply.headers


def test_cache_hit_skips_upstream():
    cfg = make_config()
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return ok_json("groq")

    cache = FakeCache()
    post = make_http_post(handler)
    run(gw.handle_chat(BODY, config=cfg, http_post=post, cache=cache))
    second = run(gw.handle_chat(BODY, config=cfg, http_post=post, cache=cache))
    assert second.from_cache is True
    assert second.headers["x-never429-cache"] == "hit"
    assert len(calls) == 1  # upstream called only once


def test_cache_disabled_with_zero_ttl():
    cfg = make_config(cache_ttl=0)
    calls = []

    def handler(request):
        calls.append(1)
        return ok_json()

    cache = FakeCache()
    post = make_http_post(handler)
    run(gw.handle_chat(BODY, config=cfg, http_post=post, cache=cache))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, cache=cache))
    assert len(calls) == 2
    assert cache.store == {}


def test_budget_cap_skips_provider():
    cfg = make_config(names=("groq", "gemini"), caps={"groq": 5})
    usage = FakeUsage(initial={})
    # Pretend groq already burned 5 requests today.
    day_key = [k for k in [gw._usage_key("groq")]][0]
    usage.counts[day_key] = 5
    post = make_http_post(router({"gemini": ok_json("gemini")}))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post,
                               usage=usage))
    assert reply.provider == "gemini"
    assert reply.attempts[0]["outcome"] == "skipped_budget"


def test_every_attempt_is_counted():
    cfg = make_config()
    usage = FakeUsage()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={}),
        "gemini": ok_json(),
    }))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    assert usage.counts[gw._usage_key("groq")] == 1
    assert usage.counts[gw._usage_key("gemini")] == 1


def test_missing_messages_is_400():
    reply = run(gw.handle_chat({"model": "default"}, config=make_config(),
                               http_post=make_http_post(lambda r: ok_json())))
    assert reply.status == 400


def test_upstream_model_name_is_rewritten():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return ok_json()

    cfg = make_config(names=("groq",))
    run(gw.handle_chat(BODY, config=cfg, http_post=make_http_post(handler)))
    assert seen["body"]["model"] == "model-groq"
    assert seen["body"]["messages"] == BODY["messages"]


def test_streaming_fails_over_before_tokens_flow():
    cfg = make_config(names=("groq", "gemini"))

    async def http_stream(url, headers, json_body, timeout):
        if "groq" in url:
            return 429, {}, None
        return 200, {}, "RAW-STREAM-HANDLE"

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream))
    assert reply.status == 200
    assert reply.raw == "RAW-STREAM-HANDLE"
    assert reply.provider == "gemini"


def test_streaming_all_fail_is_503():
    cfg = make_config(names=("groq",))

    async def http_stream(url, headers, json_body, timeout):
        return 429, {}, None

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream))
    assert reply.status == 503
    assert reply.raw is None


# --- config.py tests ------------------------------------------------------

ENV_KEYS = {
    "GROQ_API_KEY": "gk",
    "GEMINI_API_KEY": "mk",
    # cerebras and openrouter keys deliberately missing
}


def test_chain_skips_providers_without_keys():
    chain = gw_config.build_chain("default", ENV_KEYS)
    names = [s.name for s in chain]
    assert "groq" in names and "gemini" in names
    assert "cerebras" not in names and "openrouter" not in names


def test_model_map_env_override():
    env = {**ENV_KEYS, "MODEL_MAP": json.dumps({"coding": ["gemini:x-1"]})}
    chain = gw_config.build_chain("coding", env)
    assert len(chain) == 1
    assert chain[0].model == "x-1"


def test_unknown_model_falls_back_to_default_chain():
    chain = gw_config.build_chain("nonexistent-model", ENV_KEYS)
    assert len(chain) > 0


def test_base_url_override_for_demo():
    env = {**ENV_KEYS, "GROQ_BASE_URL": "http://127.0.0.1:8790/fail"}
    chain = gw_config.build_chain("default", env)
    groq = [s for s in chain if s.name == "groq"][0]
    assert groq.base_url == "http://127.0.0.1:8790/fail"


def test_bad_json_config_does_not_crash():
    env = {**ENV_KEYS, "MODEL_MAP": "{not json", "DAILY_CAPS": "??"}
    cfg = gw_config.build_config("default", env)
    assert len(cfg.chain) > 0
    assert cfg.daily_caps == {}


def test_multiple_keys_same_provider_rotate_on_401():
    # groq#1's key is dead (401); groq#2 answers. Then gemini never needed.
    cfg = GatewayConfig(chain=[
        ProviderSpec("groq", "https://groq.test", "dead-key", "m", "groq#1"),
        ProviderSpec("groq", "https://groq.test", "good-key", "m", "groq#2"),
    ])
    seen_keys = []

    def handler(request):
        seen_keys.append(request.headers["authorization"])
        if "dead-key" in request.headers["authorization"]:
            return httpx.Response(401, json={"error": "bad key"})
        return ok_json("groq")

    reply = run(gw.handle_chat(BODY, config=cfg,
                               http_post=make_http_post(handler)))
    assert reply.status == 200
    assert len(seen_keys) == 2
    assert reply.attempts[0] == {"provider": "groq#1", "outcome": "http_401"}
    assert reply.attempts[1] == {"provider": "groq#2", "outcome": "ok"}


def test_config_expands_comma_separated_keys():
    env = {"GROQ_API_KEY": "k1, k2 ,k3", "GEMINI_API_KEY": "gk"}
    chain = gw_config.build_chain("default", env)
    groq = [s for s in chain if s.name == "groq"]
    assert [s.display for s in groq] == ["groq#1", "groq#2", "groq#3"]
    assert [s.api_key for s in groq] == ["k1", "k2", "k3"]
    gemini = [s for s in chain if s.name == "gemini"]
    assert gemini[0].display == "gemini"  # single key: plain name


def test_corrupt_cache_entry_goes_upstream():
    cfg = make_config(names=("groq",))
    cache = FakeCache()
    cache.store[gw.cache_key(BODY)] = "{corrupt"
    post = make_http_post(router({"groq": ok_json("groq")}))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post, cache=cache))
    assert reply.status == 200
    assert reply.from_cache is False


def test_cached_body_round_trips_without_reparse():
    cfg = make_config(names=("groq",))
    cache = FakeCache()
    post = make_http_post(router({"groq": ok_json("groq")}))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, cache=cache))
    hit = run(gw.handle_chat(BODY, config=cfg, http_post=post, cache=cache))
    assert json.loads(hit.body)["model"] == "groq"
    assert hit.headers["x-never429-provider"] == "groq"


def test_usage_report_reads_todays_counters():
    usage = FakeUsage(initial={gw._usage_key("groq"): 7})
    report = run(gw.usage_report(["groq", "gemini"], usage))
    assert report == {"groq": 7}
    assert run(gw.usage_report(["groq"], None)) == {}


def test_mistral_via_model_map_override():
    # Mistral is not in the built-in default chain anymore; it stays
    # registered and can be chained through a MODEL_MAP override.
    env = {
        "MISTRAL_API_KEY": "mk",
        "MODEL_MAP": '{"default": ["groq:openai/gpt-oss-120b", "mistral:mistral-small-latest"]}',
    }
    chain = gw_config.build_chain("default", env)
    mistral = [s for s in chain if s.name == "mistral"]
    assert len(mistral) == 1
    assert mistral[0].base_url.startswith("https://api.mistral.ai")


def test_streaming_client_error_passes_upstream_response_through():
    # A 400 from the provider is the client's own bad request: the caller
    # should see that status and body, not a generic 503 that blames the
    # providers - same contract as the non-streaming path.
    cfg = make_config(names=("groq", "gemini"))

    async def http_stream(url, headers, json_body, timeout):
        return 400, {}, "RAW-ERROR-HANDLE"

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream))
    assert reply.status == 400
    assert reply.raw == "RAW-ERROR-HANDLE"
    assert reply.provider == "groq"
    assert len(reply.attempts) == 1  # gemini never tried


def test_streaming_missing_messages_is_400():
    reply = run(gw.handle_stream({"model": "default", "stream": True},
                                 config=make_config(), http_stream=None))
    assert reply.status == 400
    assert reply.raw is None


def test_streaming_success_carries_debug_headers():
    # A streamed answer should name the winning provider and what was
    # tried, like every other response - the entry point re-wraps the raw
    # stream with these headers.
    cfg = make_config(names=("groq",))

    async def http_stream(url, headers, json_body, timeout):
        return 200, {}, "RAW-STREAM-HANDLE"

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream))
    assert reply.status == 200
    assert reply.headers["x-never429-provider"] == "groq"
    assert reply.headers["x-never429-attempts"] == "groq:ok"


def test_streaming_failover_headers_name_the_winner():
    cfg = make_config(names=("groq", "gemini"))

    async def http_stream(url, headers, json_body, timeout):
        if "groq" in url:
            return 429, {}, None
        return 200, {}, "RAW-STREAM-HANDLE"

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream))
    assert reply.headers["x-never429-provider"] == "gemini"
    assert reply.headers["x-never429-attempts"] == "groq:http_429,gemini:ok"


def test_streaming_passthrough_carries_attempts_header():
    cfg = make_config(names=("groq", "gemini"))

    async def http_stream(url, headers, json_body, timeout):
        return 400, {}, "RAW-ERROR-HANDLE"

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream))
    assert reply.status == 400
    assert reply.headers["x-never429-attempts"] == "groq:http_400"


def test_streaming_503_carries_attempts_header():
    cfg = make_config(names=("groq",))

    async def http_stream(url, headers, json_body, timeout):
        return 429, {}, None

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream))
    assert reply.status == 503
    assert reply.headers["x-never429-attempts"] == "groq:http_429"


# --- 429 cooldown ---------------------------------------------------------


def test_429_starts_cooldown_and_next_request_skips():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    calls = {"groq": 0, "gemini": 0}

    def handler(request):
        host = request.url.host.split(".")[0]
        calls[host] += 1
        if host == "groq":
            return httpx.Response(429, json={"error": "rate limited"})
        return ok_json("gemini")

    post = make_http_post(handler)
    first = run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    assert first.provider == "gemini"
    assert calls == {"groq": 1, "gemini": 1}

    second = run(gw.handle_chat({**BODY, "messages": [{"role": "user", "content": "again"}]},
                                config=cfg, http_post=post, usage=usage))
    assert second.provider == "gemini"
    assert calls["groq"] == 1  # cooled-down key never re-tried
    assert second.attempts[0] == {"provider": "groq", "outcome": "skipped_cooldown"}
    assert second.attempts[-1]["outcome"] == "ok"


def test_cooldown_is_per_key_not_per_provider():
    cfg = GatewayConfig(chain=[
        ProviderSpec("groq", "https://groq.test", "tired-key", "m", "groq#1"),
        ProviderSpec("groq", "https://groq.test", "fresh-key", "m", "groq#2"),
    ])
    usage = FakeUsage()

    def handler(request):
        if "tired-key" in request.headers["authorization"]:
            return httpx.Response(429, json={})
        return ok_json("groq")

    post = make_http_post(handler)
    first = run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    assert first.attempts[0] == {"provider": "groq#1", "outcome": "http_429"}
    assert first.attempts[1] == {"provider": "groq#2", "outcome": "ok"}

    second = run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    # groq#1 cools down, but its sibling key is still tried immediately.
    assert second.attempts[0] == {"provider": "groq#1", "outcome": "skipped_cooldown"}
    assert second.attempts[1] == {"provider": "groq#2", "outcome": "ok"}
    assert second.status == 200


def test_500_does_not_start_cooldown():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    calls = {"groq": 0}

    def handler(request):
        if request.url.host.startswith("groq"):
            calls["groq"] += 1
            return httpx.Response(500, json={})
        return ok_json("gemini")

    post = make_http_post(handler)
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    assert calls["groq"] == 2  # transient 5xx is worth retrying next request


def test_cooldown_needs_usage_kv_and_nonzero_seconds():
    # No KV bound: nowhere to remember, every key tried every time.
    cfg = make_config(names=("groq", "gemini"))
    calls = {"groq": 0}

    def handler(request):
        if request.url.host.startswith("groq"):
            calls["groq"] += 1
            return httpx.Response(429, json={})
        return ok_json("gemini")

    post = make_http_post(handler)
    run(gw.handle_chat(BODY, config=cfg, http_post=post))
    run(gw.handle_chat(BODY, config=cfg, http_post=post))
    assert calls["groq"] == 2

    # cooldown_seconds=0 disables the feature even with KV bound.
    cfg_off = make_config(names=("groq", "gemini"))
    cfg_off.cooldown_seconds = 0
    usage = FakeUsage()
    calls["groq"] = 0
    run(gw.handle_chat(BODY, config=cfg_off, http_post=post, usage=usage))
    run(gw.handle_chat(BODY, config=cfg_off, http_post=post, usage=usage))
    assert calls["groq"] == 2


def test_streaming_429_starts_cooldown():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    calls = {"groq": 0}

    async def http_stream(url, headers, json_body, timeout):
        if "groq" in url:
            calls["groq"] += 1
            return 429, {}, None
        return 200, {}, "RAW-STREAM-HANDLE"

    first = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream, usage=usage))
    assert first.status == 200
    second = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                  http_stream=http_stream, usage=usage))
    assert calls["groq"] == 1
    assert second.attempts[0] == {"provider": "groq", "outcome": "skipped_cooldown"}


def test_retry_after_sets_cooldown_ttl():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={}, headers={"Retry-After": "5"}),
        "gemini": ok_json("gemini"),
    }))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    cooldown_puts = [p for p in usage.puts if p[0] == "cooldown:groq"]
    assert [p[2] for p in cooldown_puts] == [5]
    left = int(cooldown_puts[0][1]) - datetime.now(timezone.utc).timestamp()
    assert 0 < left <= 5


def test_retry_after_is_capped():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={}, headers={"Retry-After": "86400"}),
        "gemini": ok_json("gemini"),
    }))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    cooldown_puts = [p for p in usage.puts if p[0] == "cooldown:groq"]
    assert [p[2] for p in cooldown_puts] == [gw.MAX_RETRY_AFTER_SECONDS]
    left = int(cooldown_puts[0][1]) - datetime.now(timezone.utc).timestamp()
    assert 0 < left <= gw.MAX_RETRY_AFTER_SECONDS


def test_unparseable_retry_after_falls_back_to_config_ttl():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={}, headers={"Retry-After": "soon"}),
        "gemini": ok_json("gemini"),
    }))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    cooldown_puts = [p for p in usage.puts if p[0] == "cooldown:groq"]
    assert [p[2] for p in cooldown_puts] == [cfg.cooldown_seconds]
    left = int(cooldown_puts[0][1]) - datetime.now(timezone.utc).timestamp()
    assert 0 < left <= cfg.cooldown_seconds


def test_retry_after_zero_records_no_cooldown():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    calls = {"groq": 0}

    def handler(request):
        if request.url.host.startswith("groq"):
            calls["groq"] += 1
            return httpx.Response(429, json={}, headers={"Retry-After": "0"})
        return ok_json("gemini")

    post = make_http_post(handler)
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    # Upstream said "ready now", so the key is retried on the next request.
    assert calls["groq"] == 2
    assert not [p for p in usage.puts if p[0] == "cooldown:groq"]


def test_retry_after_parser():
    assert gw._retry_after_seconds({"retry-after": "12"}) == 12
    assert gw._retry_after_seconds({"Retry-After": "7"}) == 7  # case-insensitive
    assert gw._retry_after_seconds({"retry-after": "-3"}) == 0  # clamped
    assert gw._retry_after_seconds({"retry-after": "soon"}) is None
    assert gw._retry_after_seconds({}) is None
    assert gw._retry_after_seconds(None) is None


def test_retry_after_parser_http_date():
    from email.utils import formatdate
    import time
    headers = {"retry-after": formatdate(time.time() + 30, usegmt=True)}
    seconds = gw._retry_after_seconds(headers)
    assert seconds is not None
    assert 20 <= seconds <= 30


def test_config_reads_cooldown_seconds():
    env = {"GROQ_API_KEY": "gk", "COOLDOWN_SECONDS": "120"}
    assert gw_config.build_config("default", env).cooldown_seconds == 120
    assert gw_config.build_config("default", {"GROQ_API_KEY": "gk"}).cooldown_seconds == 60
    bad = {"GROQ_API_KEY": "gk", "COOLDOWN_SECONDS": "banana"}
    assert gw_config.build_config("default", bad).cooldown_seconds == 60
def test_cooldown_report_lists_benched_keys():
    usage = FakeUsage(initial={
        "cooldown:groq#1": 1,
        "cooldown:gemini": 1,
        gw._usage_key("groq"): 3,  # usage counters must not leak in
    })
    # Seeded value 1 parses as a long-past epoch, so nothing is left.
    assert run(gw.cooldown_report(usage)) == [
        {"provider": "gemini", "retry_in_seconds": 0},
        {"provider": "groq#1", "retry_in_seconds": 0},
    ]


def test_cooldown_report_degrades_without_kv_or_list():
    assert run(gw.cooldown_report(None)) == []

    class NoList:
        async def get(self, key):
            return None

        async def put(self, key, count, ttl):
            pass

    assert run(gw.cooldown_report(NoList())) == []


def test_cooldown_report_after_a_real_429():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={"error": "rate limited"}),
        "gemini": ok_json("gemini"),
    }))
    reply = run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    assert reply.provider == "gemini"
    report = run(gw.cooldown_report(usage))
    assert [row["provider"] for row in report] == ["groq"]
    assert 0 < report[0]["retry_in_seconds"] <= cfg.cooldown_seconds


def test_cooldown_report_reads_remaining_seconds_from_expiry():
    future = int(datetime.now(timezone.utc).timestamp()) + 120
    usage = FakeUsage(initial={"cooldown:groq": str(future)})
    report = run(gw.cooldown_report(usage))
    assert report[0]["provider"] == "groq"
    assert 0 < report[0]["retry_in_seconds"] <= 120


def test_cooldown_report_tolerates_unparseable_values():
    usage = FakeUsage(initial={"cooldown:groq": "soon"})
    assert run(gw.cooldown_report(usage)) == [
        {"provider": "groq", "retry_in_seconds": None}]


def test_429_records_expiry_epoch_as_cooldown_value():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()
    post = make_http_post(router({
        "groq": httpx.Response(429, json={"error": "rate limited"}),
        "gemini": ok_json("gemini"),
    }))
    run(gw.handle_chat(BODY, config=cfg, http_post=post, usage=usage))
    written = {key: value for key, value, _ in usage.puts}["cooldown:groq"]
    left = int(written) - datetime.now(timezone.utc).timestamp()
    assert 0 < left <= cfg.cooldown_seconds

def test_budget_report_shows_cap_used_and_remaining():
    usage = FakeUsage(initial={gw._usage_key("groq"): 5})
    report = run(gw.budget_report(["groq", "gemini"], {"groq": 900}, usage))
    assert report == {"groq": {"cap": 900, "used": 5, "remaining": 895}}


def test_budget_report_zero_used_before_first_attempt():
    usage = FakeUsage()
    report = run(gw.budget_report(["groq"], {"groq": 900}, usage))
    assert report == {"groq": {"cap": 900, "used": 0, "remaining": 900}}


def test_budget_report_skips_uncapped_providers():
    usage = FakeUsage(initial={gw._usage_key("groq"): 1,
                               gw._usage_key("gemini"): 2})
    report = run(gw.budget_report(["groq", "gemini"], {"gemini": 10}, usage))
    assert report == {"gemini": {"cap": 10, "used": 2, "remaining": 8}}


def test_budget_report_remaining_is_floored_at_zero():
    usage = FakeUsage(initial={gw._usage_key("groq"): 12})
    report = run(gw.budget_report(["groq"], {"groq": 5}, usage))
    assert report["groq"] == {"cap": 5, "used": 12, "remaining": 0}


def test_budget_report_degrades_without_kv():
    report = run(gw.budget_report(["groq"], {"groq": 5}, None))
    assert report == {"groq": {"cap": 5, "used": None, "remaining": None}}


def test_streaming_429_honors_retry_after():
    # The streaming path reads the same Retry-After the non-streaming path
    # does: the upstream's hint (120s) wins over the 60s config default.
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()

    async def http_stream(url, headers, json_body, timeout):
        if "groq" in url:
            return 429, {"retry-after": "120"}, None
        return 200, {}, "RAW-STREAM-HANDLE"

    reply = run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                                 http_stream=http_stream, usage=usage))
    assert reply.status == 200
    cooldown_puts = [p for p in usage.puts if p[0].startswith("cooldown:")]
    assert len(cooldown_puts) == 1
    assert cooldown_puts[0][2] == 120


def test_streaming_429_without_retry_after_keeps_config_ttl():
    cfg = make_config(names=("groq", "gemini"))
    usage = FakeUsage()

    async def http_stream(url, headers, json_body, timeout):
        if "groq" in url:
            return 429, {}, None
        return 200, {}, "RAW-STREAM-HANDLE"

    run(gw.handle_stream({**BODY, "stream": True}, config=cfg,
                         http_stream=http_stream, usage=usage))
    cooldown_puts = [p for p in usage.puts if p[0].startswith("cooldown:")]
    assert len(cooldown_puts) == 1
    assert cooldown_puts[0][2] == cfg.cooldown_seconds
