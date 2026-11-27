"""Hardened HexStrike Bridge — Strict Allowlisted Subprocess Exec (Zero Shell Injection)."""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests
from hex_config import CONFIG

# Path for target intelligence storage
INTEL_PATH = os.path.expanduser("~/.hexstrike/intel.json")

# Strict target allowlist: hostnames, IPv4, IPv6, CIDR-less host:port, or simple paths; never leading '-'
TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
SHELL_META_RE = re.compile(r"[;&|`$()<>\\\n\r'\"\t\x00]")

# Strictly allowlisted defensive/recon binaries constructed as argv lists (NO shell=True!)
ALLOWLISTED_TOOL_ARGV: dict[str, Any] = {
    "nmap": lambda t: ["nmap", "-sV", "-sC", "--", t],
    "portscan": lambda t: ["nmap", "-Pn", "-T4", "-p", "1-1000", "--", t],
    "whois": lambda t: ["whois", "--", t],
    "dig": lambda t: ["dig", "+nocmd", t, "ANY", "+noall", "+answer"],
    "whatweb": lambda t: ["whatweb", "-a", "1", "--", f"https://{t}"],
    "nikto": lambda t: ["nikto", "-h", f"http://{t}"],
    "searchsploit": lambda t: ["searchsploit", "--", t],
    "trivy": lambda t: ["trivy", "image", "--", t],
    "ping": lambda t: ["ping", "-c", "2", "-W", "2", "--", t],
}


def validate_target(target: str) -> str:
    """Validate target against strict allowlist to prevent flag or shell injection."""
    if not isinstance(target, str):
        raise ValueError("Target must be a string")
    cleaned = target.strip()
    if not cleaned or cleaned.startswith("-"):
        raise ValueError("Invalid target: empty or leading dash rejected")
    if ".." in cleaned or SHELL_META_RE.search(cleaned):
        raise ValueError("Invalid target: shell metacharacters or traversal rejected")
    if not TARGET_RE.fullmatch(cleaned):
        raise ValueError("Invalid target: disallowed characters")
    return cleaned


class HexBridge:
    def __init__(self) -> None:
        self.hex_url = CONFIG["HEXSTRIKE_URL"]
        self.ai_url = CONFIG["LOCALAI_URL"]
        self.session = requests.Session()
        self._ensure_intel_dir()

    def _ensure_intel_dir(self) -> None:
        os.makedirs(os.path.dirname(INTEL_PATH), exist_ok=True)
        if not os.path.exists(INTEL_PATH):
            with open(INTEL_PATH, "w", encoding="utf-8") as f:
                json.dump({}, f)

    def _get_target_intel(self, target: str) -> dict[str, Any]:
        try:
            with open(INTEL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get(target, {"history": [], "findings": {}})
        except Exception:
            return {"history": [], "findings": {}}

    def _save_target_intel(
        self, target: str, history_entry: dict[str, Any], findings: dict[str, Any] | None = None
    ) -> None:
        try:
            with open(INTEL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)

            if target not in data:
                data[target] = {"history": [], "findings": {}}

            data[target]["history"].append(history_entry)
            if findings:
                data[target]["findings"].update(findings)

            with open(INTEL_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            print(f"Intel save error: {e}")

    def get_argv(self, tool: str, target: str) -> list[str]:
        """Build a strictly allowlisted argv list for execution. Never falls back to arbitrary commands."""
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError("Tool name is required")
        key = tool.strip().lower()
        if key not in ALLOWLISTED_TOOL_ARGV:
            raise ValueError(f"Unsupported or non-allowlisted tool: {tool!r}")
        safe_target = validate_target(target)
        return list(ALLOWLISTED_TOOL_ARGV[key](safe_target))

    def get_cmd(self, tool: str, target: str) -> str:
        """Return printable command string derived strictly from allowlisted argv."""
        return " ".join(self.get_argv(tool, target))

    async def execute_stream(self, tool_or_list: str | list[str], target: str):
        tools = tool_or_list if isinstance(tool_or_list, list) else [tool_or_list]
        full_chain_output = ""

        try:
            safe_target = validate_target(target)
        except ValueError as exc:
            yield f"ERROR: Target validation failed: {exc}"
            return

        for tool in tools:
            try:
                argv = self.get_argv(tool, safe_target)
            except ValueError as exc:
                yield f"ERROR: Rejected tool '{tool}': {exc}"
                continue

            now_str = datetime.now(timezone.utc).strftime("%H:%M:%S")
            yield f"SYSTEM: [{now_str}Z] Initializing allowlisted module: {tool}..."

            try:
                process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                tool_output = ""
                assert process.stdout is not None
                while True:
                    line = await process.stdout.readline()
                    if not line:
                        break
                    decoded_line = line.decode("utf-8", errors="replace")
                    tool_output += decoded_line
                    yield decoded_line
                await process.wait()
                yield f"SYSTEM: Execution of {tool} completed with exit code {process.returncode}"
                output = tool_output

                history_entry = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "tool": tool,
                    "output": output[-5000:],
                }
                self._save_target_intel(safe_target, history_entry)
                full_chain_output += f"\n--- {tool} output ---\n{output}"
            except FileNotFoundError:
                yield f"ERROR: Binary '{argv[0]}' is not installed on this host."
            except Exception as exc:
                yield f"ERROR: Execution of {tool} failed: {exc}"

        yield "SYSTEM: Triggering Local Intelligence Analysis..."
        ai_analysis = self.ask_local_ai_with_context(
            tools[0] if len(tools) == 1 else "Playbook", safe_target, full_chain_output
        )
        yield f"AI_ANALYSIS: {ai_analysis}"

    def ask_local_ai_with_context(self, tool: str, target: str, current_output: str) -> str:
        intel = self._get_target_intel(target)
        history_context = "\n".join(
            [f"[{h['timestamp']}] {h['tool']}: {h['output'][:200]}..." for h in intel["history"][-3:]]
        )

        url = f"{self.ai_url}/chat/completions"
        prompt = (
            f"You are the HexStrike Intelligence Core. Target: {target}\n"
            f"Target History (Last 3 runs):\n{history_context}\n\n"
            f"Current Tool/Chain: {tool}\n"
            f"Current Output:\n{current_output[:3000]}\n\n"
            "Provide concise defensive analysis, observed exposures, MITRE ATT&CK mapping, and remediation steps."
        )

        payload = {
            "model": "gpt-4",
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": 1150,
        }
        try:
            response = self.session.post(url, json=payload, timeout=10)
            if not response.text.strip():
                return "Local AI endpoint returned an empty response."
            return response.json()["choices"][0]["message"]["content"]
        except Exception as e:
            return f"Local AI unavailable: {e}"

    async def execute_and_analyze(self, tool_or_list: str | list[str], target: str) -> dict[str, str]:
        full_output: list[str] = []
        async for chunk in self.execute_stream(tool_or_list, target):
            full_output.append(chunk)
        output_text = "".join(full_output)
        analysis = "No analysis available"
        if "AI_ANALYSIS: " in output_text:
            analysis = output_text.split("AI_ANALYSIS: ")[-1].strip()
        return {"output": output_text, "analysis": analysis}
