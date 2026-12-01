"""HexStrike API — Hardened analytics, HTML-escaped report generation, and safe download."""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

app = FastAPI(title="HexStrike Reports API", version="3.3.0")

LOOPBACK_ORIGINS = [
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "http://127.0.0.1:8138",
    "http://localhost:8138",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=LOOPBACK_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

INTEL_PATH = Path(os.path.expanduser("~/.hexstrike/intel.json"))
REPORTS_DIR = Path(tempfile.gettempdir()) / "hexstrike_reports"
REPORT_ID_RE = re.compile(r"^[0-9]{14}$")
ALLOWED_REPORT_FORMATS = {"html", "json", "md"}


def _load_intel() -> dict:
    if INTEL_PATH.exists():
        try:
            with open(INTEL_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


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
        tool: round(data["success"] / data["total"] * 100, 1) if data["total"] else 0
        for tool, data in tool_success.items()
    }

    avg_compromise_time = None
    if len(timestamps) >= 2:
        try:
            parsed = sorted([datetime.fromisoformat(t) for t in timestamps])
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
    top_t = sorted(
        [(str(t), len(d.get("history", []))) for t, d in targets.items()],
        key=lambda x: x[1],
        reverse=True,
    )[:5]

    findings = []
    for t, data in targets.items():
        for fk, fv in data.get("findings", {}).items():
            findings.append({"target": str(t), "finding": str(fk), "detail": str(fv)[:200]})

    now = datetime.now(timezone.utc)
    esc = lambda v: html_lib.escape(str(v), quote=True)

    top_rows_html = "\n".join(f"<tr><td>{esc(t)}</td><td>{c}</td></tr>" for t, c in top_t)
    history_rows_html = "\n".join(
        f"<tr><td>{esc(r['target'])}</td><td>{esc(r['timestamp'])}</td><td>{esc(r['tool'])}</td>"
        f"<td style='max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;' "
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

    report_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>HexStrike Report — {esc(now.strftime('%Y-%m-%d %H:%M UTC'))}</title>
<style>
  * {{ margin:0; padding:0; box-sizing:border-box; }}
  body {{ background:#0a0a0a; color:#e2e8f0; font-family:'Courier New',monospace; padding:40px; }}
  h1 {{ color:#f43f5e; margin-bottom:20px; }}
  h2 {{ color:#38bdf8; margin:20px 0 10px; border-bottom:1px solid #334155; padding-bottom:6px; }}
  .stat-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin:16px 0; }}
  .stat-card {{ background:#111827; border:1px solid #334155; padding:14px; border-radius:6px; }}
  .stat-card .val {{ font-size:1.8rem; color:#f43f5e; }}
  .stat-card .label {{ font-size:0.7rem; color:#94a3b8; text-transform:uppercase; }}
  table {{ width:100%; border-collapse:collapse; margin:12px 0; }}
  th, td {{ padding:8px 10px; border:1px solid #1e293b; text-align:left; font-size:0.8rem; }}
  th {{ background:#1e293b; color:#38bdf8; }}
  .finding {{ background:#1f1215; border-left:3px solid #f43f5e; padding:8px 12px; margin:6px 0; }}
  .footer {{ margin-top:40px; font-size:0.72rem; color:#94a3b8; text-align:center; }}
</style>
</head>
<body>
<h1>&#9666; HEXSTRIKE REPORT</h1>
<p>Generated: {esc(now.isoformat())}</p>

<div class="stat-grid">
  <div class="stat-card"><div class="val">{total}</div><div class="label">Total Runs</div></div>
  <div class="stat-card"><div class="val">{len(tools_used)}</div><div class="label">Tools Used</div></div>
  <div class="stat-card"><div class="val">{len(targets)}</div><div class="label">Targets</div></div>
  <div class="stat-card"><div class="val">{len(findings)}</div><div class="label">Findings</div></div>
</div>

<h2>Top Targets</h2>
<table>
<tr><th>Target</th><th>Run Count</th></tr>
{top_rows_html}
</table>

<h2>Run History</h2>
<table>
<tr><th>Target</th><th>Time</th><th>Tool</th><th>Output</th></tr>
{history_rows_html}
</table>

<h2>Findings</h2>
{findings_html}

<div class="footer">HexStrike Security Arsenal • Engineered by Neal Frazier Tech (@1nc0gn30) • NullAI Platform</div>
</body>
</html>"""

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_id = now.strftime("%Y%m%d%H%M%S")
    report_path = (REPORTS_DIR / f"hexstrike_report_{report_id}.html").resolve()
    if not report_path.is_relative_to(REPORTS_DIR.resolve()):
        return JSONResponse({"error": "Invalid report destination"}, status_code=400)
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
