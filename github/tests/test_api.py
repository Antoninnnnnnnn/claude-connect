"""HTTP layer: auth, the git relay contract, GitHub-style browsing."""

import base64
import gzip

import httpx
import pytest

from app.main import raw_media_type, split_ref_path


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


# --- auth ---------------------------------------------------------------------


def test_health_is_public(api):
    del api.headers["X-API-Key"]
    assert api.get("/health").json()["data"] == {
        "status": "up",
        "token_configured": True,
        "cache": {"requests": 0, "etag_hits": 0, "cache_entries": 0},
    }


def test_missing_key_gets_basic_challenge(api):
    # git only sends the user:key from the clone URL after this challenge.
    del api.headers["X-API-Key"]
    response = api.get("/me/repo/info/refs", params={"service": "git-upload-pack"})
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Basic ")


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": basic("x", "test-key")},
        {"Authorization": basic("test-key", "")},
        {"Authorization": "Bearer test-key"},
    ],
)
def test_key_accepted_from_basic_or_bearer(api, upstream, headers):
    upstream.routes[("GET", "/repos/me/repo")] = httpx.Response(200, json={"full_name": "me/repo"})
    del api.headers["X-API-Key"]
    assert api.get("/me/repo", headers=headers).status_code == 200


def test_wrong_key_is_rejected_before_upstream(api, upstream):
    response = api.get("/me/repo", headers={"X-API-Key": "nope", "Authorization": basic("x", "nope")})
    assert response.status_code == 401
    assert upstream.requests == []


def test_invalid_repo_name_never_reaches_upstream(api, upstream):
    assert api.get("/me/re%20po").status_code == 422
    assert upstream.requests == []


# --- git relay ------------------------------------------------------------------


def test_info_refs_relays_protocol_v2_and_swaps_auth(api, upstream):
    advert = b"001e# service=git-upload-pack\n0000"
    upstream.routes[("GET", "/me/repo.git/info/refs")] = httpx.Response(
        200, content=advert, headers={"Content-Type": "application/x-git-upload-pack-advertisement"}
    )
    response = api.get(
        "/me/repo.git/info/refs",
        params={"service": "git-upload-pack"},
        headers={"Git-Protocol": "version=2", "Authorization": basic("x", "test-key")},
    )
    assert response.status_code == 200 and response.content == advert
    assert response.headers["content-type"] == "application/x-git-upload-pack-advertisement"
    sent, _ = upstream.requests[0]
    assert sent.url.params["service"] == "git-upload-pack"
    assert sent.headers["git-protocol"] == "version=2"
    # The caller's credentials are replaced by the GitHub token, never forwarded.
    assert sent.headers["authorization"] == basic("x-access-token", "ghp_test")


def test_upload_pack_relays_gzip_body_and_response_untouched(api, upstream):
    request_body = gzip.compress(b"0032want 0123456789012345678901234567890123456789\n0000")
    pack = gzip.compress(b"PACK" + b"\x00" * 64)

    def handler(request, body):
        assert body == request_body
        return httpx.Response(
            200, content=pack, headers={"Content-Type": "application/x-git-upload-pack-result", "Content-Encoding": "gzip"}
        )

    upstream.routes[("POST", "/me/repo.git/git-upload-pack")] = handler
    response = api.post(
        "/me/repo/git-upload-pack",
        content=request_body,
        headers={
            "Content-Type": "application/x-git-upload-pack-request",
            "Content-Encoding": "gzip",
            "Accept-Encoding": "deflate",
        },
    )
    assert response.status_code == 200
    sent, _ = upstream.requests[0]
    assert sent.headers["content-encoding"] == "gzip"
    # Upstream is asked for git's own encodings, not httpx's defaults.
    assert sent.headers["accept-encoding"] == "deflate"
    assert response.headers["content-encoding"] == "gzip"


def test_receive_pack_is_relayed(api, upstream):
    upstream.routes[("POST", "/me/repo.git/git-receive-pack")] = httpx.Response(200, content=b"000eunpack ok\n0000")
    response = api.post("/me/repo.git/git-receive-pack", content=b"push-data")
    assert response.status_code == 200
    assert upstream.requests[0][1] == b"push-data"


def test_unknown_git_service_is_rejected(api, upstream):
    assert api.get("/me/repo/info/refs", params={"service": "git-upload-archive"}).status_code == 422
    assert api.post("/me/repo/git-upload-archive", content=b"x").status_code == 422
    assert upstream.requests == []


def test_upstream_401_never_reaches_git_as_401(api, upstream):
    # A 401 would make git blame our API key; GitHub sends one for a revoked token.
    upstream.routes[("GET", "/me/repo.git/info/refs")] = httpx.Response(401, headers={"WWW-Authenticate": "Basic"})
    response = api.get("/me/repo/info/refs", params={"service": "git-upload-pack"})
    assert response.status_code == 403
    assert "www-authenticate" not in response.headers
    assert "GITHUB_TOKEN" in response.text


def test_push_without_token_says_so(api, upstream, settings):
    settings.github_token = ""
    upstream.routes[("GET", "/me/repo.git/info/refs")] = httpx.Response(401)
    response = api.get("/me/repo/info/refs", params={"service": "git-receive-pack"})
    assert response.status_code == 403 and "Pushing needs GITHUB_TOKEN" in response.text


def test_missing_repo_is_404(api, upstream):
    response = api.get("/me/ghost/info/refs", params={"service": "git-upload-pack"})
    assert response.status_code == 404 and "not found" in response.text


# --- browsing ---------------------------------------------------------------------


def test_repo_info_gives_clone_url_on_this_host(api, upstream):
    upstream.routes[("GET", "/repos/me/repo")] = httpx.Response(
        200, json={"full_name": "me/repo", "private": True, "default_branch": "main", "permissions": {"push": True}}
    )
    data = api.get("/me/repo.git").json()["data"]
    assert upstream.requests[0][0].headers["authorization"] == "Bearer ghp_test"
    assert data["clone_url"] == "http://testserver/me/repo.git"
    assert data["private"] is True and data["can_push"] is True


def test_blob_streams_raw_content_as_plain_text(api, upstream):
    def handler(request, _):
        assert request.headers["accept"] == "application/vnd.github.raw"
        assert request.url.params["ref"] == "dev"
        return httpx.Response(200, content=b"<script>alert(1)</script>")

    upstream.routes[("GET", "/repos/me/repo/contents/web/index.html")] = handler
    response = api.get("/me/repo/blob/dev/web/index.html")
    assert response.text == "<script>alert(1)</script>"
    # Never rendered as HTML on this domain.
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in response.headers["content-security-policy"]
    # Behind Cloudflare, anything cacheable would be served to callers without the key.
    assert response.headers["cache-control"] == "private, no-store"


def test_blob_ref_with_slash_goes_in_query(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/contents/src/a.py")] = lambda request, _: httpx.Response(
        200, content=request.url.params["ref"].encode()
    )
    assert api.get("/me/repo/blob/src/a.py", params={"ref": "feature/x"}).text == "feature/x"


def test_tree_lists_dirs_first(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/contents/src")] = httpx.Response(
        200,
        json=[
            {"name": "b.py", "type": "file", "size": 3},
            {"name": "lib", "type": "dir", "size": 0},
            {"name": "A.py", "type": "file", "size": 1},
        ],
    )
    data = api.get("/me/repo/tree/main/src").json()["data"]
    assert [entry["name"] for entry in data["entries"]] == ["lib", "A.py", "b.py"]
    assert data["ref"] == "main" and data["path"] == "src"


def test_recursive_tree_caps(api, upstream, settings):
    settings.gh_max_tree_entries = 2
    upstream.routes[("GET", "/repos/me/repo/git/trees/HEAD")] = httpx.Response(
        200,
        json={
            "truncated": False,
            "tree": [
                {"path": "README.md", "type": "blob", "size": 1},
                {"path": "src", "type": "tree"},
                {"path": "src/a.py", "type": "blob", "size": 2},
                {"path": "vendor", "type": "commit"},
            ],
        },
    )
    data = api.get("/me/repo/tree", params={"recursive": True}).json()["data"]
    assert data["count"] == 2 and data["truncated"] is True
    assert [entry["path"] for entry in data["entries"]] == ["README.md", "src"]


def test_recursive_subtree_is_asked_for_directly_and_reprefixed(api, upstream):
    # GitHub answers `<ref>:<dir>` with paths relative to that directory.
    upstream.routes[("GET", "/repos/me/repo/git/trees/main:src/lib")] = httpx.Response(
        200,
        json={"truncated": False, "tree": [{"path": "a.py", "type": "blob", "size": 2}, {"path": "sub", "type": "tree"}]},
    )
    data = api.get("/me/repo/tree/main/src/lib", params={"recursive": True}).json()["data"]
    assert [entry["path"] for entry in data["entries"]] == ["src/lib/a.py", "src/lib/sub"]
    assert data["ref"] == "main" and data["path"] == "src/lib"
    # The tree-ish is one encoded path segment: its slashes cannot climb out.
    assert upstream.requests[0][0].url.raw_path == b"/repos/me/repo/git/trees/main%3Asrc%2Flib?recursive=1"


@pytest.mark.parametrize("ref", ["../../../../user", "main:secret", "a\nb"])
def test_ref_cannot_escape_the_repo(api, upstream, ref):
    # httpx resolves '..' in a URL path: an unchecked ref would reach any GitHub API
    # endpoint with the server's token.
    for url in ("/me/repo/tree", "/me/repo/blob/a.py", "/me/repo/commits"):
        assert api.get(url, params={"ref": ref, "recursive": True}).status_code == 422
    if ref.isprintable():
        assert api.get(f"/me/repo/commit/{ref}").status_code in (404, 422)
    assert upstream.requests == []


def test_branch_with_slash_in_a_github_link_is_found(api, upstream):
    # github.com/<o>/<r>/blob/feature/x/src/a.py: "feature" alone does not exist.
    upstream.routes[("GET", "/repos/me/repo/contents/src/a.py")] = lambda request, _: (
        httpx.Response(200, content=b"ok")
        if request.url.params.get("ref") == "feature/x"
        else httpx.Response(404, json={"message": "Not Found"})
    )
    response = api.get("/me/repo/blob/feature/x/src/a.py")
    assert response.status_code == 200 and response.text == "ok"
    tried = [(sent.url.path, sent.url.params.get("ref")) for sent, _ in upstream.requests]
    assert tried == [("/repos/me/repo/contents/x/src/a.py", "feature"), ("/repos/me/repo/contents/src/a.py", "feature/x")]


def test_missing_file_is_still_404_after_ref_fallback(api, upstream):
    response = api.get("/me/repo/blob/main/a..b/c.txt")
    assert response.status_code == 404 and response.json()["error_code"] == "not_found"
    # "main/a..b" cannot be a ref, so it is not tried.
    assert len(upstream.requests) == 1


def test_tree_with_slashed_branch_and_no_path(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/contents/")] = lambda request, _: (
        httpx.Response(200, json=[{"name": "a", "type": "file", "size": 1}])
        if request.url.params.get("ref") == "feature/x"
        else httpx.Response(404, json={"message": "Not Found"})
    )
    upstream.routes[("GET", "/repos/me/repo/contents/x")] = httpx.Response(404, json={"message": "Not Found"})
    data = api.get("/me/repo/tree/feature/x").json()["data"]
    assert data["ref"] == "feature/x" and data["path"] == "" and data["count"] == 1


def test_archive_follows_codeload_redirect_without_leaking_it(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/tarball/main")] = httpx.Response(
        302, headers={"Location": "https://codeload.test/me/repo/tar.gz/main?token=SECRET"}
    )
    upstream.routes[("GET", "/me/repo/tar.gz/main")] = httpx.Response(200, content=b"tarbytes")
    response = api.get("/me/repo/archive/main.tar.gz")
    assert response.content == b"tarbytes"
    assert "SECRET" not in str(response.headers)
    assert 'filename="repo-main.tar.gz"' in response.headers["content-disposition"]


def test_rate_limit_is_reported(api, upstream):
    upstream.routes[("GET", "/repos/me/repo")] = httpx.Response(403, headers={"x-ratelimit-remaining": "0"})
    response = api.get("/me/repo")
    assert response.status_code == 429 and response.json()["error_code"] == "rate_limited"


def test_upstream_422_is_the_callers_mistake_with_githubs_reason(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/commits")] = httpx.Response(
        422, json={"message": "No commit found for SHA: nope"}
    )
    response = api.get("/me/repo/commits", params={"ref": "nope"})
    assert response.status_code == 422
    body = response.json()
    assert body["error_code"] == "invalid_request" and "No commit found for SHA: nope" in body["error"]


def test_empty_repository_is_reported_as_such(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/contents/")] = httpx.Response(404, json={"message": "This repository is empty."})
    response = api.get("/me/repo/tree")
    assert response.status_code == 409 and response.json()["error_code"] == "empty_repository"


def test_renamed_repo_redirect_is_followed(api, upstream):
    upstream.routes[("GET", "/repos/me/old")] = httpx.Response(
        301, headers={"Location": "https://api.test/repositories/42"}, json={"message": "Moved Permanently"}
    )
    upstream.routes[("GET", "/repositories/42")] = httpx.Response(200, json={"full_name": "me/new"})
    assert api.get("/me/old").json()["data"]["full_name"] == "me/new"


def test_unknown_endpoint_keeps_the_error_envelope(api):
    response = api.get("/me/repo/pull/3")
    assert response.status_code == 404
    assert response.json()["ok"] is False and response.json()["error_code"] == "unknown_endpoint"


def test_validation_error_has_error_code(api):
    response = api.get("/me/repo/commits", params={"limit": 0})
    assert response.status_code == 422 and response.json()["error_code"] == "invalid_request"


def test_commit_lists_files_with_capped_patch(api, upstream, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "MAX_PATCH_CHARS", 5)
    upstream.routes[("GET", "/repos/me/repo/commits/abc123")] = httpx.Response(
        200,
        json={
            "sha": "abc123",
            "commit": {"message": "Fix it\n", "author": {"name": "Me", "date": "2026-01-01T00:00:00Z"}},
            "parents": [{"sha": "p1"}],
            "stats": {"additions": 2, "deletions": 1, "total": 3},
            "files": [
                {"filename": "a.py", "status": "modified", "additions": 2, "deletions": 1, "patch": "@@ -1 +1 @@ long"},
                {"filename": "b.png", "status": "renamed", "previous_filename": "old.png", "additions": 0, "deletions": 0},
            ],
        },
    )
    data = api.get("/me/repo/commit/abc123").json()["data"]
    assert data["message"] == "Fix it" and data["parents"] == ["p1"] and data["files_count"] == 2
    first, second = data["files"]
    assert first["patch"] == "@@ -1" and first["patch_truncated"] is True
    assert second["patch"] is None and second["previous_path"] == "old.png"
    data = api.get("/me/repo/commit/abc123", params={"patch": False}).json()["data"]
    assert "patch" not in data["files"][0]


def test_commit_diff_is_plain_text(api, upstream):
    def handler(request, _):
        assert request.headers["accept"] == "application/vnd.github.diff"
        return httpx.Response(200, content=b"diff --git a/a b/a")

    upstream.routes[("GET", "/repos/me/repo/commits/abc123")] = handler
    response = api.get("/me/repo/commit/abc123.diff")
    assert response.text == "diff --git a/a b/a"
    assert response.headers["content-type"] == "text/plain; charset=utf-8"


def test_path_traversal_is_rejected(api, upstream):
    assert api.get("/me/repo/blob/main/a/%2E%2E/b").status_code == 422
    assert upstream.requests == []


# --- helpers ------------------------------------------------------------------------


def test_split_ref_path():
    assert split_ref_path("main/src/app.py", None) == ("main", "src/app.py")
    assert split_ref_path("main", None) == ("main", "")
    assert split_ref_path("", None) == (None, "")
    assert split_ref_path("src/app.py", "feature/x") == ("feature/x", "src/app.py")


@pytest.mark.parametrize(
    "path,expected",
    [
        ("a.py", "text/plain; charset=utf-8"),
        ("Makefile", "text/plain; charset=utf-8"),
        ("logo.svg", "text/plain; charset=utf-8"),
        ("page.html", "text/plain; charset=utf-8"),
        ("data.json", "text/plain; charset=utf-8"),
        ("lib.rs", "text/plain; charset=utf-8"),
        ("app.ts", "text/plain; charset=utf-8"),
        ("page.mht", "text/plain; charset=utf-8"),
        ("setup.sql", "text/plain; charset=utf-8"),
        ("photo.png", "image/png"),
        ("doc.pdf", "application/pdf"),
        ("font.woff2", "font/woff2"),
    ],
)
def test_raw_media_type(path, expected):
    assert raw_media_type(path) == expected


# --- ETag conditional caching ------------------------------------------------------


def test_etag_304_returns_cached_payload_and_updates_health_stats(api, upstream):
    calls = 0

    def handler(request, _):
        nonlocal calls
        calls += 1
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"ETag": '"v1"'})
        return httpx.Response(
            200,
            json={"full_name": "me/repo", "default_branch": "main"},
            headers={"ETag": '"v1"'},
        )

    upstream.routes[("GET", "/repos/me/repo")] = handler

    first = api.get("/me/repo").json()["data"]
    second = api.get("/me/repo").json()["data"]
    assert first == second
    assert first["full_name"] == "me/repo"
    assert calls == 2
    assert upstream.requests[0][0].headers.get("if-none-match") is None
    assert upstream.requests[1][0].headers.get("if-none-match") == '"v1"'

    health = api.get("/health").json()["data"]["cache"]
    assert health == {"requests": 2, "etag_hits": 1, "cache_entries": 1}


def test_etag_200_with_new_etag_refreshes_cached_entry(api, upstream):
    version = ["v1"]

    def handler(request, _):
        if request.headers.get("if-none-match") == f'"{version[0]}"':
            return httpx.Response(304)
        return httpx.Response(
            200,
            json={"full_name": "me/repo", "description": version[0]},
            headers={"ETag": f'"{version[0]}"'},
        )

    upstream.routes[("GET", "/repos/me/repo")] = handler
    assert api.get("/me/repo").json()["data"]["description"] == "v1"
    version[0] = "v2"
    assert api.get("/me/repo").json()["data"]["description"] == "v2"
    assert api.get("/me/repo").json()["data"]["description"] == "v2"
    assert upstream.requests[-1][0].headers.get("if-none-match") == '"v2"'
    assert api.get("/health").json()["data"]["cache"]["etag_hits"] == 1


def test_etag_lru_eviction_respects_max_entries(api, upstream, settings):
    settings.gh_cache_max_entries = 2
    for name in ("r1", "r2", "r3"):
        upstream.routes[("GET", f"/repos/me/{name}")] = httpx.Response(
            200, json={"full_name": f"me/{name}"}, headers={"ETag": f'"{name}"'}
        )

    api.get("/me/r1")
    api.get("/me/r2")
    # Touch r1 so r2 becomes least recently used.
    upstream.routes[("GET", "/repos/me/r1")] = httpx.Response(304)
    api.get("/me/r1")
    # Adding r3 evicts r2, keeping r1 and r3.
    api.get("/me/r3")

    health = api.get("/health").json()["data"]["cache"]
    assert health["cache_entries"] == 2
    # Next call for r2 should NOT send If-None-Match because it was evicted.
    api.get("/me/r2")
    assert upstream.requests[-1][0].headers.get("if-none-match") is None


# --- pulls, issues, search, actions/runs -------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "/me/repo/pulls",
        "/me/repo/pulls/1",
        "/me/repo/issues",
        "/me/repo/issues/1",
        "/me/repo/search?q=foo",
        "/me/repo/actions/runs",
    ],
)
def test_new_endpoints_enforce_api_key(api, upstream, path):
    response = api.get(path, headers={"X-API-Key": "wrong"})
    assert response.status_code == 401
    assert upstream.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/me/re%20po/pulls",
        "/me/re%20po/pulls/1",
        "/me/re%20po/issues",
        "/me/re%20po/issues/1",
        "/me/re%20po/search?q=foo",
        "/me/re%20po/actions/runs",
    ],
)
def test_new_endpoints_enforce_repo_name_validation(api, upstream, path):
    response = api.get(path)
    assert response.status_code == 422
    assert upstream.requests == []


def test_list_pulls_forwards_filters_and_formats_items(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/pulls")] = httpx.Response(
        200,
        json=[
            {
                "number": 42,
                "title": "Add caching",
                "state": "open",
                "draft": False,
                "user": {"login": "alice"},
                "head": {"ref": "feat/cache"},
                "base": {"ref": "main"},
                "labels": [{"name": "enhancement"}],
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-02T00:00:00Z",
                "merged_at": None,
                "html_url": "https://github.com/me/repo/pull/42",
            }
        ],
    )
    response = api.get(
        "/me/repo/pulls",
        params={"state": "all", "sort": "updated", "direction": "desc", "per_page": 10, "page": 2},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["page"] == 2 and data["count"] == 1 and data["has_more"] is False
    assert data["pulls"][0]["number"] == 42
    assert data["pulls"][0]["head"] == "feat/cache"
    assert data["pulls"][0]["labels"] == ["enhancement"]
    sent = upstream.requests[0][0]
    assert dict(sent.url.params) == {
        "state": "all",
        "sort": "updated",
        "direction": "desc",
        "per_page": "10",
        "page": "2",
    }


def test_get_pull_with_optional_files_and_comments(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/pulls/42")] = httpx.Response(
        200,
        json={
            "number": 42,
            "title": "Add caching",
            "state": "open",
            "body": "PR description",
            "merged": False,
            "mergeable": True,
            "commits": 2,
            "additions": 10,
            "deletions": 2,
            "changed_files": 1,
            "comments": 1,
            "review_comments": 1,
            "user": {"login": "alice"},
            "head": {"ref": "feat/cache", "sha": "aaa"},
            "base": {"ref": "main", "sha": "bbb"},
        },
    )
    upstream.routes[("GET", "/repos/me/repo/pulls/42/files")] = httpx.Response(
        200,
        json=[{"filename": "app.py", "status": "modified", "additions": 10, "deletions": 2, "patch": "@@ -1 +1 @@"}],
    )
    upstream.routes[("GET", "/repos/me/repo/issues/42/comments")] = httpx.Response(
        200,
        json=[{"id": 1, "user": {"login": "bob"}, "body": "LGTM", "created_at": "2026-01-02T00:00:00Z"}],
    )
    upstream.routes[("GET", "/repos/me/repo/pulls/42/comments")] = httpx.Response(
        200,
        json=[
            {
                "id": 2,
                "user": {"login": "bob"},
                "body": "Nit",
                "path": "app.py",
                "line": 12,
                "created_at": "2026-01-02T00:01:00Z",
            }
        ],
    )

    basic_pr = api.get("/me/repo/pulls/42").json()["data"]
    assert basic_pr["body"] == "PR description"
    assert "files" not in basic_pr and "comments" not in basic_pr
    assert len(upstream.requests) == 1

    full_pr = api.get("/me/repo/pulls/42", params={"include_files": True, "include_comments": True}).json()["data"]
    assert full_pr["files"][0]["path"] == "app.py"
    assert full_pr["comments"][0]["body"] == "LGTM"
    assert full_pr["review_comments"][0]["path"] == "app.py"
    assert full_pr["review_comments"][0]["line"] == 12


def test_list_issues_excludes_prs_by_default(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/issues")] = httpx.Response(
        200,
        json=[
            {"number": 1, "title": "Bug", "state": "open", "user": {"login": "alice"}, "labels": [{"name": "bug"}]},
            {
                "number": 2,
                "title": "PR disguised as issue",
                "state": "open",
                "user": {"login": "bob"},
                "pull_request": {"url": "https://api.test/repos/me/repo/pulls/2"},
            },
        ],
    )
    without_prs = api.get("/me/repo/issues", params={"labels": "bug"}).json()["data"]
    assert [item["number"] for item in without_prs["issues"]] == [1]
    assert upstream.requests[0][0].url.params["labels"] == "bug"

    with_prs = api.get("/me/repo/issues", params={"include_prs": True}).json()["data"]
    assert [item["number"] for item in with_prs["issues"]] == [1, 2]
    assert with_prs["issues"][1]["is_pull_request"] is True


def test_get_issue_includes_comments_by_default(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/issues/5")] = httpx.Response(
        200,
        json={"number": 5, "title": "Crash", "state": "open", "body": "Traceback...", "comments": 1},
    )
    upstream.routes[("GET", "/repos/me/repo/issues/5/comments")] = httpx.Response(
        200,
        json=[{"id": 10, "user": {"login": "carol"}, "body": "Confirmed"}],
    )

    with_comments = api.get("/me/repo/issues/5").json()["data"]
    assert with_comments["body"] == "Traceback..."
    assert with_comments["comments"][0]["body"] == "Confirmed"
    assert len(upstream.requests) == 2

    without_comments = api.get("/me/repo/issues/5", params={"include_comments": False}).json()["data"]
    assert "comments" not in without_comments
    assert len(upstream.requests) == 3


def test_search_scopes_to_repo_and_blocks_scope_override(api, upstream):
    upstream.routes[("GET", "/search/code")] = httpx.Response(
        200,
        json={
            "total_count": 1,
            "incomplete_results": False,
            "items": [{"name": "main.py", "path": "app/main.py", "sha": "abc", "html_url": "https://github.com/x"}],
        },
    )
    upstream.routes[("GET", "/search/issues")] = httpx.Response(
        200,
        json={"total_count": 1, "items": [{"number": 9, "title": "Fix bug", "state": "open"}]},
    )
    upstream.routes[("GET", "/search/commits")] = httpx.Response(
        200,
        json={
            "total_count": 1,
            "items": [
                {
                    "sha": "def123",
                    "commit": {"message": "Init\n", "author": {"name": "Dev", "date": "2026-01-01T00:00:00Z"}},
                }
            ],
        },
    )

    code = api.get("/me/repo/search", params={"q": "FastAPI"}).json()["data"]
    assert code["type"] == "code" and code["items"][0]["path"] == "app/main.py"
    assert upstream.requests[0][0].url.params["q"] == "FastAPI repo:me/repo"

    issues = api.get("/me/repo/search", params={"q": "bug", "type": "issues"}).json()["data"]
    assert issues["items"][0]["number"] == 9
    assert upstream.requests[1][0].url.params["q"] == "bug repo:me/repo"

    commits_res = api.get("/me/repo/search", params={"q": "Init", "type": "commits"}).json()["data"]
    assert commits_res["items"][0]["sha"] == "def123"
    assert upstream.requests[2][0].url.params["q"] == "Init repo:me/repo"

    # Attempting to escape the repo scope is rejected before hitting upstream.
    before = len(upstream.requests)
    for bad_q in ("secret repo:other/private", "org:other foo", "-user:someone bar"):
        assert api.get("/me/repo/search", params={"q": bad_q}).status_code == 422
    assert len(upstream.requests) == before


def test_list_action_runs_filters_and_validates_branch(api, upstream):
    upstream.routes[("GET", "/repos/me/repo/actions/runs")] = httpx.Response(
        200,
        json={
            "total_count": 1,
            "workflow_runs": [
                {
                    "id": 999,
                    "name": "CI",
                    "workflow_id": 12,
                    "run_number": 55,
                    "event": "push",
                    "status": "completed",
                    "conclusion": "success",
                    "head_branch": "main",
                    "head_sha": "abc123",
                    "actor": {"login": "alice"},
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:02:00Z",
                    "html_url": "https://github.com/me/repo/actions/runs/999",
                }
            ],
        },
    )
    response = api.get(
        "/me/repo/actions/runs",
        params={"status": "completed", "branch": "main", "per_page": 5, "page": 1},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total_count"] == 1 and data["runs"][0]["conclusion"] == "success"
    assert dict(upstream.requests[0][0].url.params) == {
        "per_page": "5",
        "page": "1",
        "status": "completed",
        "branch": "main",
    }

    assert api.get("/me/repo/actions/runs", params={"branch": "../evil"}).status_code == 422
    assert len(upstream.requests) == 1


def test_private_repo_without_access_returns_404_on_new_endpoints(api, upstream):
    response = api.get("/other/secret/pulls")
    assert response.status_code == 404
    assert response.json()["error_code"] == "not_found"
