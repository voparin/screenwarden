import re

import pytest


def test_page_has_strict_csp_and_no_inline_code(client):
    r = client.get("/")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "default-src 'none'" in csp
    assert "unsafe" not in csp
    # Everything inline would be blocked by the policy
    assert not re.search(r"<style|\sstyle=|\son\w+=|<script(?![^>]*\ssrc=)", r.text)


def test_page_assets_are_served_locally(client):
    page = client.get("/").text
    assets = re.findall(r'<(?:link|script)[^>]*(?:href|src)="([^"]+)"', page)
    assert len(assets) == 3
    for path in assets:
        assert path.startswith("/static/")
        r = client.get(path)
        assert r.status_code == 200
        assert r.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("path", ["/static/../__init__.py", "/static/%2e%2e/__init__.py", "/static/missing.js"])
def test_nothing_else_is_served(client, path):
    assert client.get(path).status_code == 404


def test_install_script_is_served_and_matches_the_repo_copy(client):
    from pathlib import Path
    r = client.get("/install.sh")
    assert r.status_code == 200
    assert r.text.startswith("#!/usr/bin/env bash")
    original = Path(__file__).parents[2] / "scripts" / "get-screenwarden.sh"
    assert r.text == original.read_text()
