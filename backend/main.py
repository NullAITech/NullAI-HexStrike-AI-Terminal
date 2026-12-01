"""Hardened HexStrike FastAPI Backend — Loopback CORS, Safe Subprocess Exec, Anti-Traversal & SSRF Guard."""

from __future__ import annotations

import asyncio
import csv
import html as html_lib
import io
import ipaddress
import json
import os
import re
import socket
import subprocess
import tempfile
from datetime import datetime as dt, timezone
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from core.hex_bridge import HexBridge, validate_target

INTEL_PATH = Path(os.path.expanduser("~/.hexstrike/intel.json"))
STRIKE_PATH = os.path.expanduser("~/.hexstrike/strikes.json")
SESSION_PATH = os.path.expanduser("~/.hexstrike/sessions.json")
REPORTS_DIR = Path(tempfile.gettempdir()) / "hexstrike_reports"
TEMPLATES_PATH = Path(os.path.expanduser("~/.hexstrike/templates.json"))

LOOPBACK_ORIGINS = [
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://127.0.0.1:8138",
    "http://localhost:8138",
]

REPORT_ID_RE = re.compile(r"^[0-9]{14}$")
SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PORTS_RE = re.compile(r"^[0-9,-]{1,64}$")
ALLOWED_REPORT_FORMATS = {"html", "json", "md"}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _load_intel() -> dict:
    if INTEL_PATH.exists():
        try:
            with open(INTEL_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def _ensure_dirs() -> None:
    os.makedirs(os.path.dirname(STRIKE_PATH), exist_ok=True)
    os.makedirs(os.path.dirname(SESSION_PATH), exist_ok=True)


def _load_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {} if default is None else default


def _save_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)


def _validate_ports_spec(ports: str) -> str:
    cleaned = (ports or "1-1000").strip()
    if not PORTS_RE.fullmatch(cleaned) or cleaned.startswith("-"):
        raise HTTPException(status_code=400, detail="Invalid port range syntax")
    return cleaned


def _validate_fingerprint_url(target: str) -> str:
    """Enforce SSRF guard on /api/fingerprint: reject RFC1918, link-local, IMDS, and non-HTTP schemes unless loopback."""
    raw = (target or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Target is required")
    if "://" not in raw:
        raw = f"https://{raw}"
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="Only http and https schemes are allowed")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise HTTPException(status_code=400, detail="Missing hostname")

    # Explicitly allow loopback testing targets (127.0.0.1, localhost, ::1)
    if host in LOOPBACK_HOSTS:
        return parsed.geturl()

    # Reject raw private / link-local / IMDS / reserved IPs
    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
            or str(ip_obj) == "169.254.169.254"
        ):
            raise HTTPException(status_code=403, detail="SSRF guard: private/link-local/IMDS IP blocked")
    except ValueError:
        # Hostname — resolve and ensure no resolved IP is private/link-local/IMDS
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                addr = info[4][0]
                ip_obj = ipaddress.ip_address(addr)
                if (
                    ip_obj.is_private
                    or ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_multicast
                    or ip_obj.is_reserved
                    or str(ip_obj) == "169.254.169.254"
                ):
                    raise HTTPException(status_code=403, detail="SSRF guard: hostname resolves to blocked address")
        except HTTPException:
            raise
        except socket.gaierror as exc:
            raise HTTPException(status_code=400, detail=f"DNS resolution failed: {exc}") from exc

    return parsed.geturl()


app = FastAPI(title="HexStrike Backend API", version="3.3.0")
bridge = HexBridge()

app.add_middleware(
    CORSMiddleware,
    allow_origins=LOOPBACK_ORIGINS,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


class StrikeRequest(BaseModel):
    tool: str
    target: str


class SessionSaveRequest(BaseModel):
    name: str
    target: str
    tool_logs: list = []
    ai_logs: list = []
    settings: dict = {}
    compromise_level: int = 0
    tool_history: list = []


class ScheduleStrikeRequest(BaseModel):
    tool: str
    target: str
    schedule_time: str
    notes: str = ""


class PortscanRequest(BaseModel):
    host: str
    ports: str = "1-1000"
    deep: bool = False


class ShareRequest(BaseModel):
    target: str
    session_name: str = ""
    recipients: list = []


@app.post("/execute")
async def execute(req: StrikeRequest):
    try:
        bridge.get_argv(req.tool, req.target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await bridge.execute_and_analyze(req.tool, req.target)


@app.get("/target-intel")
async def get_target_intel(target: str):
    try:
        safe_target = validate_target(target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return bridge._get_target_intel(safe_target)


@app.get("/export-report")
async def export_report(target: str):
    try:
        safe_target = validate_target(target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    intel = bridge._get_target_intel(safe_target)
    if not intel or not intel["history"]:
        return {"error": "No intelligence found for target."}

    report = f"# HexStrike Sovereign Report: {safe_target}\n"
    report += f"**Generated:** {dt.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}\n\n"
    report += "---\n\n"
    report += f"## Target Information\n\n- **Target:** `{safe_target}`\n\n"

    total_strikes = len(intel["history"])
    tools_used = set(h["tool"] for h in intel["history"])
    report += f"## Summary\n\n- **Total Runs:** {total_strikes}\n- **Tools Used:** {', '.join(sorted(tools_used))}\n- **Findings:** {len(intel.get('findings', {}))}\n\n"

    report += "## Run History\n\n"
    for i, h in enumerate(intel["history"], 1):
        report += f"### {i}. {h['tool']} — `{h['timestamp']}`\n\n"
        report += f"**Status:** {h.get('status', 'UNKNOWN')}\n\n"
        report += f"**Output:**\n```\n{h.get('output', 'N/A')}\n```\n\n"

    if intel.get("findings"):
        report += "## Findings\n\n"
        for fk, fv in intel["findings"].items():
            report += f"- **{fk}:** {fv}\n"
        report += "\n"

    report += "---\n*HexStrike Security Arsenal • Engineered by Neal Frazier Tech (@1nc0gn30) • NullAI Platform*"
    return {"report": report}


@app.get("/execute-stream")
async def execute_stream(tool: str, target: str):
    try:
        bridge.get_argv(tool, target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    async def event_generator():
        async for chunk in bridge.execute_stream(tool, target):
            yield f"data: {chunk}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/api/ping")
async def ping_target(host: str):
    try:
        safe_host = validate_target(host)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        result = subprocess.run(
            ["ping", "-c", "2", "-W", "2", "--", safe_host],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        reachable = result.returncode == 0
        return {"host": safe_host, "reachable": reachable, "output": (result.stdout or result.stderr)[-500:]}
    except Exception as e:
        return {"host": safe_host, "reachable": False, "error": str(e)}


@app.post("/api/session/save")
async def save_session(req: SessionSaveRequest):
    if not SESSION_NAME_RE.fullmatch(req.name):
        raise HTTPException(status_code=400, detail="Invalid session name")
    _ensure_dirs()
    sessions = _load_json(SESSION_PATH, {})
    sessions[req.name] = {
        "target": req.target,
        "tool_logs": req.tool_logs[-200:],
        "ai_logs": req.ai_logs[-200:],
        "settings": req.settings,
        "compromise_level": req.compromise_level,
        "tool_history": req.tool_history[-50:],
        "saved_at": dt.now(timezone.utc).isoformat(),
    }
    _save_json(SESSION_PATH, sessions)
    return {"status": "saved", "name": req.name}


@app.get("/api/session/load")
async def load_session(name: str):
    sessions = _load_json(SESSION_PATH, {})
    return sessions.get(name, {"error": f"Session '{name}' not found"})


@app.get("/api/session/list")
async def list_sessions():
    return {"sessions": _load_json(SESSION_PATH, {})}


@app.delete("/api/session/delete")
async def delete_session(name: str):
    sessions = _load_json(SESSION_PATH, {})
    if name in sessions:
        del sessions[name]
        _save_json(SESSION_PATH, sessions)
        return {"status": "deleted", "name": name}
    return {"error": f"Session '{name}' not found"}


@app.get("/api/export-json")
async def export_json(target: str):
    try:
        safe_target = validate_target(target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    intel = bridge._get_target_intel(safe_target)
    if not intel or not intel["history"]:
        return {"error": "No intelligence found for target."}
    return intel


@app.get("/api/export-csv")
async def export_csv(target: str):
    try:
        safe_target = validate_target(target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    intel = bridge._get_target_intel(safe_target)
    if not intel or not intel["history"]:
        return {"error": "No intelligence found for target."}
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["timestamp", "tool", "status", "output"])
    for h in intel["history"]:
        writer.writerow([h.get("timestamp", ""), h.get("tool", ""), h.get("status", ""), str(h.get("output", ""))[:200]])
    return {"csv": output.getvalue()}


@app.get("/api/portscan")
async def portscan(host: str, ports: str = "1-1000"):
    try:
        safe_host = validate_target(host)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    safe_ports = _validate_ports_spec(ports)
    try:
        result = subprocess.run(
            ["nmap", "-Pn", "-T4", "-p", safe_ports, "--", safe_host],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return {"host": safe_host, "ports": safe_ports, "output": result.stdout[-3000:] or result.stderr[-3000:]}
    except Exception as e:
        return {"host": safe_host, "error": str(e)}


@app.post("/api/strike/schedule")
async def schedule_strike(req: ScheduleStrikeRequest):
    try:
        safe_target = validate_target(req.target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _ensure_dirs()
    strikes = _load_json(STRIKE_PATH, {})
    strike_id = f"strike_{len(strikes) + 1}_{int(dt.now(timezone.utc).timestamp())}"
    strikes[strike_id] = {
        "id": strike_id,
        "tool": req.tool,
        "target": safe_target,
        "schedule_time": req.schedule_time,
        "notes": req.notes,
        "created_at": dt.now(timezone.utc).isoformat(),
        "status": "scheduled",
    }
    _save_json(STRIKE_PATH, strikes)
    return {"status": "scheduled", "strike_id": strike_id, "strike": strikes[strike_id]}


@app.get("/api/strike/history")
async def strike_history(target: str):
    strikes = _load_json(STRIKE_PATH, {})
    target_strikes = [{"id": sid, **s} for sid, s in strikes.items() if s.get("target") == target]
    target_strikes.sort(key=lambda x: x.get("created_at", ""))
    return {"target": target, "count": len(target_strikes), "strikes": target_strikes}


@app.get("/api/target/info")
async def target_info(target: str):
    try:
        safe_target = validate_target(target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    result: dict = {
        "target": safe_target,
        "dns": {},
        "whois": {},
        "fetched_at": dt.now(timezone.utc).isoformat(),
    }
    try:
        addr_info = socket.getaddrinfo(safe_target, None)
        ips = list(set(a[4][0] for a in addr_info if a[0] == socket.AF_INET))
        result["dns"]["ips"] = ips
        result["dns"]["resolved"] = True
    except socket.gaierror as e:
        result["dns"]["error"] = str(e)
        result["dns"]["resolved"] = False

    if result["dns"].get("ips"):
        result["dns"]["reverse"] = {}
        for ip in result["dns"]["ips"]:
            try:
                rev = socket.gethostbyaddr(ip)
                result["dns"]["reverse"][ip] = rev[0]
            except socket.herror:
                result["dns"]["reverse"][ip] = "unknown"

    try:
        proc = await asyncio.create_subprocess_exec(
            "whois",
            "--",
            safe_target,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
        if proc.returncode == 0:
            output = stdout.decode("utf-8", errors="replace")
            result["whois"]["raw"] = output[:5000]
            for line in output.splitlines():
                line_lower = line.lower()
                if "domain name:" in line_lower:
                    result["whois"]["domain"] = line.split(":", 1)[1].strip()
                elif "registrar:" in line_lower:
                    result["whois"]["registrar"] = line.split(":", 1)[1].strip()
                elif "creation date:" in line_lower:
                    result["whois"]["created"] = line.split(":", 1)[1].strip()
                elif "expiry date:" in line_lower or "expiration date:" in line_lower:
                    result["whois"]["expires"] = line.split(":", 1)[1].strip()
                elif "name server:" in line_lower:
                    result["whois"].setdefault("name_servers", []).append(line.split(":", 1)[1].strip())
        else:
            result["whois"]["error"] = stderr.decode("utf-8", errors="replace")[:500]
    except FileNotFoundError:
        result["whois"]["error"] = "whois command not available"
    except asyncio.TimeoutError:
        result["whois"]["error"] = "WHOIS lookup timed out"
    except Exception as e:
        result["whois"]["error"] = str(e)
    return result


@app.post("/api/collaborate/share")
async def collaborate_share(req: ShareRequest):
    """Share target session as JSON file safely contained inside ~/.hexstrike/shared."""
    try:
        safe_target = validate_target(req.target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    _ensure_dirs()
    sessions = _load_json(SESSION_PATH, {})
    default_name = re.sub(r"[^A-Za-z0-9_-]", "_", f"shared_{safe_target}_{int(dt.now(timezone.utc).timestamp())}")[:64]
    session_name = req.session_name.strip() if req.session_name else default_name
    if not SESSION_NAME_RE.fullmatch(session_name):
        raise HTTPException(status_code=400, detail="Invalid session_name; allowed [A-Za-z0-9_-]{1,64}")

    share_dir = Path(os.path.expanduser("~/.hexstrike/shared")).resolve()
    share_dir.mkdir(parents=True, exist_ok=True)
    share_path = (share_dir / f"{session_name}.json").resolve()
    if not share_path.is_relative_to(share_dir):
        raise HTTPException(status_code=400, detail="Path traversal rejected")

    share_data = {
        "session_name": session_name,
        "target": safe_target,
        "shared_at": dt.now(timezone.utc).isoformat(),
        "recipients": req.recipients,
        "intel": bridge._get_target_intel(safe_target),
    }
    _save_json(str(share_path), share_data)

    sessions[session_name] = {
        "target": safe_target,
        "shared_at": share_data["shared_at"],
        "path": f"~/.hexstrike/shared/{session_name}.json",
        "recipients": req.recipients,
    }
    _save_json(SESSION_PATH, sessions)
    return {
        "status": "shared",
        "session_name": session_name,
        "path": f"~/.hexstrike/shared/{session_name}.json",
        "recipients": req.recipients,
    }


@app.get("/api/health")
async def health():
    return {
        "status": "online",
        "backend": "hexstrike",
        "version": "3.3.0",
        "timestamp": dt.now(timezone.utc).isoformat(),
        "features": [
            "strike-schedule",
            "strike-history",
            "target-info",
            "collaborate-share",
            "deep-portscan",
            "ssrf-guard",
        ],
    }


@app.post("/api/portscan/deep")
async def deep_portscan(req: PortscanRequest):
    try:
        safe_host = validate_target(req.host)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    safe_ports = _validate_ports_spec(req.ports)

    if req.deep:
        cmd = ["nmap", "-sV", "-sC", "-O", "-Pn", "-T4", "-p", safe_ports, "--", safe_host]
    else:
        cmd = ["nmap", "-sV", "-sC", "-Pn", "-T4", "-p", safe_ports, "--", safe_host]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
        return {
            "host": safe_host,
            "ports": safe_ports,
            "deep": req.deep,
            "command": " ".join(cmd),
            "output": stdout.decode("utf-8", errors="replace"),
            "stderr": stderr.decode("utf-8", errors="replace"),
            "exit_code": proc.returncode,
        }
    except asyncio.TimeoutError:
        return {"host": safe_host, "error": "Deep scan timed out after 300s"}
    except FileNotFoundError:
        return {"host": safe_host, "error": "nmap not installed"}
    except Exception as e:
        return {"host": safe_host, "error": str(e)}


@app.get("/api/analytics")
async def analytics():
    intel = _load_intel()
    total_strikes = 0
    tool_hits: dict[str, int] = {}
    target_counts: dict[str, int] = {}
    timestamps: list[str] = []
    for target, data in intel.items():
        history = data.get("history", [])
        target_counts[target] = len(history)
        total_strikes += len(history)
        for entry in history:
            tool = entry.get("tool", "unknown")
            tool_hits[tool] = tool_hits.get(tool, 0) + 1
            ts = entry.get("timestamp", "")
            if ts:
                timestamps.append(ts)
    tool_success: dict[str, dict[str, int]] = {}
    for target, data in intel.items():
        for entry in data.get("history", []):
            tool = entry.get("tool", "unknown")
            output = entry.get("output", "")
            if tool not in tool_success:
                tool_success[tool] = {"success": 0, "total": 0}
            tool_success[tool]["total"] += 1
            if len(output) > 50:
                tool_success[tool]["success"] += 1
    success_by_tool = {
        tool: round(d["success"] / d["total"] * 100, 1) if d["total"] else 0 for tool, d in tool_success.items()
    }
    avg_compromise_time = None
    if len(timestamps) >= 2:
        try:
            parsed = sorted([dt.fromisoformat(t) for t in timestamps])
            span = (parsed[-1] - parsed[0]).total_seconds()
            avg_compromise_time = round(span / len(parsed), 1)
        except Exception:
            avg_compromise_time = None
    top_targets = sorted(target_counts.items(), key=lambda x: x[1], reverse=True)[:10]
    return JSONResponse(
        {
            "total_strikes": total_strikes,
            "success_rate_by_tool": success_by_tool,
            "avg_compromise_time_seconds": avg_compromise_time,
            "top_targets": [{"target": t, "strikes": c} for t, c in top_targets],
            "unique_tools": len(tool_hits),
            "unique_targets": len(intel),
        }
    )


@app.post("/api/report/generate")
async def generate_report(request: Request):
    intel = _load_intel()
    try:
        body = await request.json()
    except Exception:
        body = {}
    target_filter = body.get("target") if isinstance(body, dict) else None
    targets = {target_filter: intel[target_filter]} if target_filter and target_filter in intel else intel
    rows = []
    for t, data in targets.items():
        for h in data.get("history", []):
            rows.append(
                {
                    "target": str(t),
                    "timestamp": str(h.get("timestamp", "")),
                    "tool": str(h.get("tool", "")),
                    "output_preview": str(h.get("output", ""))[:300],
                }
            )
    total = len(rows)
    tools_used = set(r["tool"] for r in rows)
    top_t = sorted([(str(t), len(d.get("history", []))) for t, d in targets.items()], key=lambda x: x[1], reverse=True)[:5]
    findings = []
    for t, data in targets.items():
        for fk, fv in data.get("findings", {}).items():
            findings.append({"target": str(t), "finding": str(fk), "detail": str(fv)[:200]})

    now = dt.now(timezone.utc)
    esc = lambda v: html_lib.escape(str(v), quote=True)
    top_rows = "\n".join(f"<tr><td>{esc(t)}</td><td>{c}</td></tr>" for t, c in top_t)
    hist_rows = "\n".join(
        f"<tr><td>{esc(r['target'])}</td><td>{esc(r['timestamp'])}</td><td>{esc(r['tool'])}</td>"
        f"<td style='max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap' "
        f"title='{esc(r['output_preview'])}'>{esc(r['output_preview'])}</td></tr>"
        for r in rows[:200]
    )
    findings_html = (
        "\n".join(
            f'<div class="finding"><strong>{esc(f["finding"])}</strong> — {esc(f["detail"])}</div>'
            for f in findings[:50]
        )
        if findings
        else '<p style="color:#64748B">No findings recorded.</p>'
    )
    report_html = (
        f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"UTF-8\"><title>HexStrike Report</title>"
        f"<style>*{{margin:0;padding:0;box-sizing:border-box}}body{{background:#0a0a0a;color:#e2e8f0;"
        f"font-family:'Courier New',monospace;padding:40px}}h1{{color:#f43f5e;margin-bottom:20px}}"
        f"h2{{color:#38bdf8;margin:20px 0 10px;border-bottom:1px solid #334155;padding-bottom:6px}}"
        f"table{{width:100%;border-collapse:collapse;margin:12px 0}}th,td{{padding:8px 10px;border:1px solid #1e293b;"
        f"text-align:left;font-size:0.8rem}}th{{background:#1e293b;color:#38bdf8}}"
        f".finding{{background:#1f1215;border-left:3px solid #f43f5e;padding:8px 12px;margin:6px 0}}</style></head>"
        f"<body><h1>&#9666; HEXSTRIKE REPORT</h1><p>Generated: {esc(now.isoformat())}</p>"
        f"<p>Total Runs: {total} | Tools: {len(tools_used)} | Targets: {len(targets)} | Findings: {len(findings)}</p>"
        f"<h2>Top Targets</h2><table><tr><th>Target</th><th>Runs</th></tr>{top_rows}</table>"
        f"<h2>History</h2><table><tr><th>Target</th><th>Time</th><th>Tool</th><th>Output</th></tr>{hist_rows}</table>"
        f"<h2>Findings</h2>{findings_html}</body></html>"
    )
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_id = now.strftime("%Y%m%d%H%M%S")
    report_path = (REPORTS_DIR / f"hexstrike_report_{report_id}.html").resolve()
    if not report_path.is_relative_to(REPORTS_DIR.resolve()):
        raise HTTPException(status_code=400, detail="Invalid report path")
    with open(report_path, "w", encoding="utf-8") as f:
        f.write(report_html)
    return JSONResponse({"report_id": report_id, "format": "html", "filename": report_path.name})


@app.get("/api/report/download")
async def download_report(format: str = "html", id: str | None = None):
    fmt = (format or "html").strip().lower()
    if fmt not in ALLOWED_REPORT_FORMATS:
        return JSONResponse({"error": "Unsupported format; allowed: html, json, md"}, status_code=400)
    reports_root = REPORTS_DIR.resolve()
    if id is not None:
        if not REPORT_ID_RE.fullmatch(id):
            return JSONResponse({"error": "Invalid report id; expected 14-digit timestamp"}, status_code=400)
        report_path = (reports_root / f"hexstrike_report_{id}.{fmt}").resolve()
    else:
        candidates = sorted(reports_root.glob(f"hexstrike_report_*.{fmt}"), reverse=True)
        if not candidates:
            return JSONResponse({"error": "No report found. Generate one first."}, status_code=404)
        report_path = candidates[0].resolve()
    if not report_path.is_relative_to(reports_root):
        return JSONResponse({"error": "Invalid report path"}, status_code=400)
    if not report_path.is_file():
        return JSONResponse({"error": "Report not found"}, status_code=404)
    media_map = {
        "html": "text/html; charset=utf-8",
        "json": "application/json; charset=utf-8",
        "md": "text/markdown; charset=utf-8",
    }
    return FileResponse(report_path, media_type=media_map[fmt], filename=report_path.name)


def _load_templates() -> list:
    if TEMPLATES_PATH.exists():
        try:
            with open(TEMPLATES_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def _save_templates(templates: list) -> None:
    TEMPLATES_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(TEMPLATES_PATH, "w", encoding="utf-8") as f:
        json.dump(templates, f, indent=2)


@app.get("/api/templates")
async def list_templates():
    return JSONResponse(_load_templates())


@app.post("/api/templates")
async def create_template(req: dict):
    templates = _load_templates()
    template = {"id": f"tpl_{len(templates) + 1}", "name": req.get("name", "Untitled"), "command": req.get("command", "")}
    templates.append(template)
    _save_templates(templates)
    return JSONResponse(template)


@app.delete("/api/templates/{template_id}")
async def delete_template(template_id: str):
    templates = [t for t in _load_templates() if t.get("id") != template_id]
    _save_templates(templates)
    return JSONResponse({"deleted": True})


@app.get("/api/fingerprint")
async def fingerprint(target: str):
    """SSRF-guarded HTTP fingerprint with enforced TLS verification and bounded body/timeout."""
    safe_url = _validate_fingerprint_url(target)
    try:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=5, connect=3)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                safe_url,
                headers={"User-Agent": "HexStrike-Defensive-Auditor/3.2"},
                ssl=True,
                allow_redirects=False,
            ) as resp:
                await resp.content.read(16384)
                headers = dict(resp.headers)
                server = headers.get("Server", "unknown")
                tech = []
                header_lower = {k.lower(): v for k, v in headers.items()}
                combined = f"{server} {headers}".lower()
                for tech_name, keywords in [
                    ("WordPress", ["wordpress"]),
                    ("Apache", ["apache"]),
                    ("nginx", ["nginx"]),
                    ("IIS", ["iis"]),
                    ("Tomcat", ["tomcat"]),
                    ("Node.js", ["node"]),
                    ("PHP", ["php"]),
                    ("ASP.NET", ["asp.net"]),
                ]:
                    if any(kw in combined for kw in keywords):
                        tech.append(tech_name)
                security_headers = [
                    h
                    for h in [
                        "Strict-Transport-Security",
                        "Content-Security-Policy",
                        "X-Frame-Options",
                        "X-Content-Type-Options",
                        "Referrer-Policy",
                    ]
                    if h.lower() in header_lower
                ]
                return JSONResponse(
                    {
                        "target": safe_url,
                        "status": resp.status,
                        "server": server,
                        "technology": tech,
                        "security_headers": security_headers,
                        "headers": {
                            k: v
                            for k, v in headers.items()
                            if k.lower() in ["server", "x-powered-by", "x-aspnet-version"]
                        },
                    }
                )
    except HTTPException:
        raise
    except Exception as e:
        return JSONResponse(
            {"target": safe_url, "error": str(e), "server": "unknown", "technology": [], "security_headers": []},
            status_code=502,
        )


ui_dist = Path(__file__).resolve().parent.parent / "ui" / "dist"
if ui_dist.exists():
    app.mount("/", StaticFiles(directory=str(ui_dist), html=True), name="static_ui")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
