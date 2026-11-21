#!/usr/bin/env python3
"""Bridge a legacy stdio client to Nira's authenticated HTTP MCP endpoint."""

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SLOT_DIRECTORY = Path("/run/nira-mcp-stdio")
HOSTED_CONFIG = Path("/var/lib/nira-hq/codex-mcp.json")
SLOT_COUNT = 4


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, destination):
        return None


def reserve_slot():
    import fcntl

    for index in range(SLOT_COUNT):
        slot = (SLOT_DIRECTORY / str(index)).open("ab")
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            slot.close()
            continue
        return slot
    return None


def write_result(result):
    print(json.dumps(result, separators=(",", ":")), flush=True)


def forward_requests(url, token):
    opener = urllib.request.build_opener(NoRedirects())
    version = None
    while line := sys.stdin.buffer.readline(MAX_REQUEST_BYTES + 1):
        if len(line) > MAX_REQUEST_BYTES:
            print("Nira MCP: request exceeds the 1 MiB limit.", file=sys.stderr)
            return 1
        if not line.strip():
            continue
        has_id = False
        try:
            payload = json.loads(line)
            if not isinstance(payload, dict):
                continue
            has_id = "id" in payload
            request_id = payload.get("id")
            headers = {
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if version:
                headers["MCP-Protocol-Version"] = version
            request = urllib.request.Request(url, data=line, headers=headers, method="POST")
            with opener.open(request, timeout=75) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("Response too large")
            if not raw:
                continue
            result = json.loads(raw)
            if payload.get("method") == "initialize":
                version = result.get("result", {}).get("protocolVersion")
            write_result(result)
        except urllib.error.HTTPError as error:
            error.close()
            if has_id:
                write_result({"jsonrpc": "2.0", "id": request_id, "error": {
                    "code": -32001, "message": f"Nira HTTP request rejected ({error.code}).",
                }})
        except Exception:
            if has_id:
                write_result({"jsonrpc": "2.0", "id": request_id, "error": {
                    "code": -32603, "message": "Nira bridge failed. Check connectivity and configuration.",
                }})
    return 0


def main():
    config = Path(os.environ.get("NIRA_MCP_CONFIG", Path(__file__).resolve().parents[1] / ".private/mcp.json"))
    try:
        data = json.loads(config.read_text())
        url, token = data["url"], data["token"]
        if not url.startswith(("https://", "http://localhost:", "http://127.0.0.1:")):
            raise ValueError("Invalid URL")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("Nira MCP: configure NIRA_MCP_CONFIG with a private url/token JSON file.", file=sys.stderr)
        return 1

    if config.resolve() != HOSTED_CONFIG:
        return forward_requests(url, token)
    try:
        slot = reserve_slot()
    except OSError:
        print("Nira MCP: the hosted stdio slot directory is unavailable. Use HTTPS MCP.", file=sys.stderr)
        return 1
    if slot is None:
        print("Nira MCP: all four legacy stdio slots are occupied. Retry or use HTTPS MCP.", file=sys.stderr)
        return 1
    with slot:
        return forward_requests(url, token)


if __name__ == "__main__":
    sys.exit(main())
