import time

from app.proxy_pool import ProxyPool, line_label, load_proxy_file, parse_proxy_line


def test_parse_provider_and_url_formats():
    assert parse_proxy_line("http://gw.example:1000:user:pass_country-FR_session-ABC") == \
        "http://user:pass_country-FR_session-ABC@gw.example:1000"
    assert parse_proxy_line("http://user:pw@gw:1") == "http://user:pw@gw:1"
    assert parse_proxy_line("# comment") is None and parse_proxy_line("  ") is None


def test_load_file_dedupes_and_skips_comments(tmp_path):
    f = tmp_path / "p.txt"
    f.write_text("# x\nhttp://h:1:u:p_session-A\nhttp://h:1:u:p_session-A\nhttp://h:1:u:p_session-B\n")
    assert load_proxy_file(str(f)) == ["http://u:p_session-A@h:1", "http://u:p_session-B@h:1"]
    assert load_proxy_file(str(tmp_path / "missing")) == []


def test_label_hides_credentials():
    assert line_label("http://u:secret_session-XQ65GDM4R@h:1") == "session-5GDM4R"
    assert "secret" not in line_label("http://u:secret@h:1")


def test_label_extracts_session_token_before_dash_colon_or_at():
    assert line_label("http://user-country-fr-session-6k7yab-time-30:pass@gw.example:8000") == "session-6k7yab"
    assert line_label("http://user-session-9z1x2c:secret@gw.example:8000") == "session-9z1x2c"
    assert line_label("http://user:pass-session-abc123@gw.example:8000") == "session-abc123"
    assert line_label("http://user-session--time-30:secret@gw.example:8000") == "gw.example:8000"
    assert line_label("http://user:secret-session-@gw.example:8000") == "gw.example:8000"
    assert line_label(None) == "direct"
    assert line_label("") == "direct"


def test_acquire_avoid_picks_different_line_when_available():
    pool = ProxyPool(["a", "b"], min_gap=0)
    first, _ = pool.acquire()
    second, _ = pool.acquire(avoid={first})
    assert second != first
    # Avoiding all lines still falls back cleanly instead of crashing.
    fallback, _ = pool.acquire(avoid={"a", "b"})
    assert fallback in {"a", "b"}


def test_least_recently_used_spreads_over_every_line():
    pool = ProxyPool(["a", "b", "c"], min_gap=60)
    picks = [pool.acquire() for _ in range(3)]
    assert sorted(line for line, _ in picks) == ["a", "b", "c"]
    assert all(wait == 0 for _, wait in picks)


def test_per_ip_pacing_makes_the_caller_wait_instead_of_bursting():
    pool = ProxyPool(["a"], min_gap=30, max_wait=60)
    assert pool.acquire() == ("a", 0.0)
    line, wait = pool.acquire()
    assert line == "a" and 29 < wait <= 30


def test_rested_line_is_skipped_until_every_line_rests():
    pool = ProxyPool(["a", "b"], min_gap=0, rest=300)
    pool.rest("a")
    assert {pool.acquire()[0] for _ in range(4)} == {"b"}
    pool.rest("b")
    line, wait = pool.acquire()
    assert line == "a" and wait == 0, "all resting: take the earliest to wake, no long wait"
    assert pool.stats()["resting"] == 2


def test_sticky_session_expiry_is_reported_once():
    pool = ProxyPool(["a"], min_gap=0, sticky_ttl=0.05)
    pool.acquire()
    assert pool.session_expired("a") is False
    time.sleep(0.06)
    assert pool.session_expired("a") is True
    assert pool.session_expired("a") is False


def test_wait_is_capped_so_a_burst_never_builds_a_queue_of_minutes():
    pool = ProxyPool(["a", "b"], min_gap=20, max_wait=5)
    waits = [pool.acquire()[1] for _ in range(60)]
    assert max(waits) <= 5.0, "no caller waits longer than max_wait, whatever the burst"
    assert pool.stats()["saturated"] > 0, "saturation is reported so the operator adds lines"


def test_consecutive_failures_back_off_and_a_success_clears_them():
    pool = ProxyPool(["a", "b"], min_gap=0, rest=60)
    now = time.monotonic()
    pool.rest("a"); first = pool._rest_until["a"] - now
    pool.rest("a"); second = pool._rest_until["a"] - now
    pool.rest("a"); third = pool._rest_until["a"] - now
    assert 59 < first < 62 and 179 < second < 182 and 539 < third < 542
    pool.ok("a")
    pool._rest_until["a"] = 0.0
    pool.rest("a")
    assert 59 < pool._rest_until["a"] - time.monotonic() < 62, "strikes were cleared by the success"


def test_light_penalty_for_a_slow_line_adds_no_strike():
    pool = ProxyPool(["a"], min_gap=0, rest=60)
    pool.rest("a", seconds=45)
    assert 44 < pool._rest_until["a"] - time.monotonic() < 46
    pool._rest_until["a"] = 0.0
    pool.rest("a")
    assert 59 < pool._rest_until["a"] - time.monotonic() < 62
