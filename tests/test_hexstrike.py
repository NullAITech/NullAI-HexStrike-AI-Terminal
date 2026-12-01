"""Comprehensive security, HTTP, MCP, CLI, and backend test suite for HexStrike Security Arsenal v3.2."""

from __future__ import annotations

import http.client
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from mcp_server import (
    audit_http_headers,
    audit_local_repo,
    compute_shannon_entropy,
    get_tool_command,
    load_tools_catalog,
    mcp_tool_definitions,
    run_socket_port_scan,
)
from server import HexStrikeHTTPHandler, ThreadedHTTPServer


@pytest.fixture(scope="module")
def live_server():
    srv = ThreadedHTTPServer(("127.0.0.1", 0), HexStrikeHTTPHandler)
    port = srv.server_port
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def _request(port: int, method: str, path: str, headers: dict | None = None, body: bytes | str | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = headers or {}
        if body is not None and isinstance(body, str):
            body = body.encode("utf-8")
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, dict(resp.getheaders()), data
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Core Catalog, Command Sanitization & Defensive Security Engines
# ---------------------------------------------------------------------------

def test_tools_catalog_loading():
    catalog = load_tools_catalog()
    assert isinstance(catalog, list)
    assert len(catalog) >= 150
    sample = catalog[0]
    for key in ("id", "name", "category", "usefulness"):
        assert key in sample


def test_get_tool_command_and_injection_rejection():
    nmap_cmd = get_tool_command("nmap", "127.0.0.1")
    assert "nmap" in nmap_cmd and "127.0.0.1" in nmap_cmd and "--" in nmap_cmd

    sqlmap_cmd = get_tool_command("sqlmap", "example.com")
    assert "sqlmap" in sqlmap_cmd and "example.com" in sqlmap_cmd

    # Shell injection and leading flags MUST be rejected
    for bad in ("127.0.0.1;id", "$(whoami)", "`id`", "-oN /tmp/pwn", "127.0.0.1\nid", "../etc/passwd"):
        with pytest.raises(ValueError):
            get_tool_command("nmap", bad)

    with pytest.raises(ValueError):
        get_tool_command("nmap;id", "127.0.0.1")


def test_socket_port_scan_loopback_enforced(live_server):
    res = run_socket_port_scan("127.0.0.1", [live_server, 59999, 99999], timeout=0.2)
    assert res["host"] == "127.0.0.1"
    assert res["loopback_enforced"] is True
    assert live_server in res["open_ports"]
    assert res["scanned_count"] == 2  # 99999 out-of-range filtered out

    with pytest.raises(ValueError):
        run_socket_port_scan("1.1.1.1", [80], allow_external=False)


def test_defensive_engines_headers_entropy_audit(live_server, tmp_path):
    # Live loopback header audit
    hdr_live = audit_http_headers(url=f"http://127.0.0.1:{live_server}/")
    assert hdr_live["mode"] == "loopback_live"
    assert hdr_live["http_status"] == 200
    assert hdr_live["score"] >= 70
    assert hdr_live["disclosures"] == []  # No Python version leak

    # Offline empty headers MUST score 0 (never fake 100/100!)
    hdr_empty = audit_http_headers(raw_headers="Content-Type: text/plain\n")
    assert hdr_empty["score"] == 0
    assert hdr_empty["grade"] == "F"

    # External live probe blocked
    with pytest.raises(ValueError):
        audit_http_headers(url="https://example.com")

    # Exact Shannon entropy
    zero_ent = compute_shannon_entropy(data=b"\x00" * 128)
    assert zero_ent["shannon_entropy"] == 0.0
    assert zero_ent["classification"] == "LOW_ENTROPY / STRUCTURED"

    max_ent = compute_shannon_entropy(data=bytes(range(256)))
    assert max_ent["shannon_entropy"] == 8.0
    assert max_ent["classification"] == "PACKED / ENCRYPTED"

    hex_ent = compute_shannon_entropy(data="41424344", is_hex=True)
    assert hex_ent["byte_count"] == 4 and hex_ent["shannon_entropy"] == 2.0

    # Local repo static audit
    sample = tmp_path / "unsafe.py"
    sample.write_text("import subprocess\nsubprocess.run('ls', shell=True)\n", encoding="utf-8")
    audit_res = audit_local_repo(str(tmp_path))
    assert audit_res["scanned_files"] == 1
    assert audit_res["finding_count"] >= 1
    assert any(f["rule_id"] == "HS-SEC-001" for f in audit_res["findings"])


# ---------------------------------------------------------------------------
# 2. Standalone :8138 HTTP Hardening, Security Headers & Negative Inputs
# ---------------------------------------------------------------------------

def test_http_security_headers_and_head_and_host_guard(live_server):
    # GET / security headers & zero Python version leak
    status, hdrs, body = _request(live_server, "GET", "/")
    assert status == 200
    hdrs_l = {k.lower(): v for k, v in hdrs.items()}
    assert hdrs_l.get("x-content-type-options") == "nosniff"
    assert hdrs_l.get("x-frame-options") == "SAMEORIGIN"
    assert hdrs_l.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert "content-security-policy" in hdrs_l
    assert "python" not in hdrs_l.get("server", "").lower()
    assert "access-control-allow-origin" not in hdrs_l  # Never wildcard *!
    assert b"HexStrike Security Arsenal" in body

    # HEAD / returns 200 with 0 body bytes
    h_status, _, h_body = _request(live_server, "HEAD", "/")
    assert h_status == 200
    assert h_body == b""

    # HEAD on missing path -> 404
    h404, _, _ = _request(live_server, "HEAD", "/does-not-exist")
    assert h404 == 404

    # Host DNS-rebinding attack -> 400
    evil_status, _, _ = _request(live_server, "GET", "/health", headers={"Host": "evil.example.invalid"})
    assert evil_status == 400

    # Cross-origin OPTIONS / POST -> 403
    opt_status, _, _ = _request(
        live_server,
        "OPTIONS",
        "/api/status",
        headers={"Origin": "https://evil.example.invalid"},
    )
    assert opt_status == 403

    post_evil, _, _ = _request(
        live_server,
        "POST",
        "/api/execute",
        headers={"Origin": "https://evil.example.invalid", "Content-Type": "application/json"},
        body="{}",
    )
    assert post_evil == 403

    # Loopback origin reflected cleanly
    opt_ok, opt_hdrs, _ = _request(
        live_server,
        "OPTIONS",
        "/api/status",
        headers={"Origin": "http://127.0.0.1:3000"},
    )
    assert opt_ok == 204
    assert {k.lower(): v for k, v in opt_hdrs.items()}.get("access-control-allow-origin") == "http://127.0.0.1:3000"


def test_http_endpoints_and_negative_cases(live_server):
    # /health
    st, hdrs, data = _request(live_server, "GET", "/health")
    assert st == 200
    assert {k.lower(): v for k, v in hdrs.items()}.get("cache-control") == "no-store"
    health = json.loads(data)
    assert health["version"] == "3.3.0"
    assert health["mcp_tools"] == 8
    assert health["arsenal_count"] >= 150

    # Invalid min_score -> 400 (no crash!)
    st_bad, _, _ = _request(live_server, "GET", "/api/tools?min_score=abc")
    assert st_bad == 400

    # External scan blocked -> 400
    st_ext, _, _ = _request(live_server, "GET", "/api/scan?target=8.8.8.8&ports=53")
    assert st_ext == 400

    # Loopback scan -> 200
    st_ok, _, scan_raw = _request(live_server, "GET", f"/api/scan?target=127.0.0.1&ports={live_server},59998")
    assert st_ok == 200
    assert live_server in json.loads(scan_raw)["open_ports"]

    # Path traversal blocked -> 404
    st_trav, _, _ = _request(live_server, "GET", "/../README.md")
    assert st_trav == 404

    # Malformed POST JSON -> 400
    st_json, _, _ = _request(live_server, "POST", "/api/execute", headers={"Content-Type": "application/json"}, body="{bad")
    assert st_json == 400

    # Oversized POST (> 64 KiB) -> 413
    st_big, _, _ = _request(
        live_server,
        "POST",
        "/api/entropy",
        headers={"Content-Type": "application/json"},
        body=b"A" * 70000,
    )
    assert st_big == 413

    # POST /api/headers (offline raw)
    st_hdr, _, hdr_raw = _request(
        live_server,
        "POST",
        "/api/headers",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"raw_headers": "X-Content-Type-Options: nosniff\nX-Frame-Options: DENY\n"}),
    )
    assert st_hdr == 200
    assert json.loads(hdr_raw)["score"] == 30

    # POST /api/entropy
    st_ent, _, ent_raw = _request(
        live_server,
        "POST",
        "/api/entropy",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"data": "AAAAAAAAAAAAAAAA"}),
    )
    assert st_ent == 200
    assert json.loads(ent_raw)["shannon_entropy"] == 0.0

    # POST /api/audit
    st_aud, _, aud_raw = _request(
        live_server,
        "POST",
        "/api/audit",
        headers={"Content-Type": "application/json"},
        body=json.dumps({"path": str(ROOT / "README.md")}),
    )
    assert st_aud == 200
    assert json.loads(aud_raw)["scanned_files"] == 1


# ---------------------------------------------------------------------------
# 3. All 8 MCP Tools over Stdio JSON-RPC 2.0
# ---------------------------------------------------------------------------

def test_mcp_tool_definitions_count_is_8():
    tools = mcp_tool_definitions()
    names = {t["name"] for t in tools}
    expected = {
        "hexstrike_list_tools",
        "hexstrike_generate_cmd",
        "hexstrike_port_scan",
        "hexstrike_target_intel",
        "hexstrike_generate_report",
        "hexstrike_audit_headers",
        "hexstrike_shannon_entropy",
        "hexstrike_audit_repo",
    }
    assert len(tools) == 8
    assert names == expected


def test_mcp_stdio_all_8_tools():
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "mcp_server.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def rpc(req: dict) -> dict:
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    try:
        r1 = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert r1["result"]["serverInfo"]["version"] == "3.3.0"

        r2 = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert len(r2["result"]["tools"]) == 8

        r3 = rpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "hexstrike_list_tools", "arguments": {"min_usefulness": 10}}})
        assert json.loads(r3["result"]["content"][0]["text"])["count"] >= 1

        r4 = rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "hexstrike_generate_cmd", "arguments": {"tool": "nmap", "target": "127.0.0.1"}}})
        assert "nmap -sV -sC -- 127.0.0.1" in json.loads(r4["result"]["content"][0]["text"])["command"]

        r5 = rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "hexstrike_port_scan", "arguments": {"host": "127.0.0.1", "ports": [59997]}}})
        assert json.loads(r5["result"]["content"][0]["text"])["host"] == "127.0.0.1"

        r6 = rpc({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "hexstrike_target_intel", "arguments": {"target": "127.0.0.1"}}})
        assert json.loads(r6["result"]["content"][0]["text"])["target"] == "127.0.0.1"

        r7 = rpc({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "hexstrike_generate_report", "arguments": {"target": "127.0.0.1"}}})
        assert "Timestamp (UTC)" in r7["result"]["content"][0]["text"]

        r8 = rpc({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "hexstrike_audit_headers", "arguments": {"raw_headers": "X-Content-Type-Options: nosniff\n"}}})
        assert json.loads(r8["result"]["content"][0]["text"])["score"] == 15

        r9 = rpc({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "hexstrike_shannon_entropy", "arguments": {"data": "ABCD"}}})
        assert json.loads(r9["result"]["content"][0]["text"])["shannon_entropy"] == 2.0

        r10 = rpc({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "hexstrike_audit_repo", "arguments": {"path": str(ROOT / "LICENSE")}}})
        assert json.loads(r10["result"]["content"][0]["text"])["scanned_files"] == 0 or json.loads(r10["result"]["content"][0]["text"])["finding_count"] == 0
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(timeout=3)


# ---------------------------------------------------------------------------
# 4. CLI Subcommands & Backend Security Invariants
# ---------------------------------------------------------------------------

def test_cli_subcommands(live_server):
    for args in (
        ["list", "--json"],
        ["cmd", "sqlmap", "127.0.0.1", "--json"],
        ["headers", "--url", f"http://127.0.0.1:{live_server}/", "--json"],
        ["entropy", "--file", str(ROOT / "README.md"), "--json"],
        ["audit", "--path", str(ROOT / "README.md"), "--json"],
        ["status", "--port", str(live_server), "--json"],
    ):
        res = subprocess.run([sys.executable, str(ROOT / "cli.py"), *args], capture_output=True, text=True)
        assert res.returncode == 0, f"CLI failed for {args}: {res.stderr}"
        parsed = json.loads(res.stdout)
        assert isinstance(parsed, dict)


def test_hex_bridge_anti_injection_and_no_shell():
    bridge_src = (ROOT / "backend" / "core" / "hex_bridge.py").read_text(encoding="utf-8")
    assert "create_subprocess_shell" not in bridge_src

    from core.hex_bridge import HexBridge

    hb = HexBridge()
    argv = hb.get_argv("nmap", "127.0.0.1")
    assert argv == ["nmap", "-sV", "-sC", "--", "127.0.0.1"]

    with pytest.raises(ValueError):
        hb.get_argv("rm -rf /", "127.0.0.1")

    with pytest.raises(ValueError):
        hb.get_argv("nmap", "127.0.0.1;cat /etc/passwd")

    with pytest.raises(ValueError):
        hb.get_argv("nmap", "--script=vuln")


def test_backend_ssrf_and_traversal_guards():
    from fastapi import HTTPException
    import backend.main as bm

    # SSRF guard blocks IMDS & RFC1918
    for blocked in ("http://169.254.169.254/latest/meta-data/", "http://10.0.0.1/", "http://192.168.1.1/", "file:///etc/passwd"):
        with pytest.raises(HTTPException):
            bm._validate_fingerprint_url(blocked)

    # Loopback explicitly permitted for local testing
    assert bm._validate_fingerprint_url("http://127.0.0.1:8138/health").startswith("http://127.0.0.1:8138")

    # Verify wildcard CORS is gone from both main.py and backend/main.py
    assert 'allow_origins=["*"]' not in (ROOT / "main.py").read_text(encoding="utf-8")
    assert 'allow_origins=["*"]' not in (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
    assert "html_lib.escape" in (ROOT / "main.py").read_text(encoding="utf-8")
    assert "html_lib.escape" in (ROOT / "backend" / "main.py").read_text(encoding="utf-8")
