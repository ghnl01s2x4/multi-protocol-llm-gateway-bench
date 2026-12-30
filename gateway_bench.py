"""Compare documented capabilities offline or send one billable text probe per selected protocol."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from time import perf_counter
from urllib.parse import quote, urlsplit

MATRIX = Path(__file__).with_name("benchmark_matrix_2026.json")
PROMPT = "Reply with the single word OK."


def markdown(matrix: dict) -> str:
    protocols = matrix["protocols"]
    columns = ["Gateway", *(p["name"] for p in protocols.values()), "ZDR", "SSE", "Use case"]

    def row(cells):
        return "| " + " | ".join(cell.replace("|", r"\|") for cell in cells) + " |"

    lines = [f'# {matrix["title"]}', "", f'As of {matrix["as_of"]}. {matrix["scope"]}', "",
             row(columns), row(["---"] * len(columns))]
    for g in matrix["gateways"]:
        lines.append(row([g["name"], *(g["protocols"][p] for p in protocols),
                          g["zdr"], g["sse"], g["fit"]]))
    lines += ["", *(f"- `{k}` — {v}" for k, v in matrix["legend"].items()), ""]
    lines += [f'- {p["name"]} `{p["path"]}`' for p in protocols.values()]
    lines += ["", *matrix["srcapi_terms"].values()]
    return "\n".join(lines)


def request_spec(protocol, model, key, auth):
    headers = {"Accept": "text/event-stream"}
    if auth == "auto":
        auth = {"messages": "anthropic", "gemini": "google"}.get(protocol, "bearer")
    if auth == "bearer":
        headers["Authorization"] = f"Bearer {key}"
    else:
        header = {"anthropic": "x-api-key", "google": "x-goog-api-key", "portkey": "x-portkey-api-key"}
        headers[header[auth]] = key
    if protocol == "messages":
        headers["anthropic-version"] = "2023-06-01"
    body = {"model": model, "stream": True}
    if protocol == "gemini":
        body = {"contents": [{"role": "user", "parts": [{"text": PROMPT}]}],
                "generationConfig": {"maxOutputTokens": 128}}
    elif protocol == "responses":
        body.update(input=PROMPT, store=False, max_output_tokens=128)
    else:
        body["messages"] = [{"role": "user", "content": PROMPT}]
        body["max_tokens" if protocol == "messages" else "max_completion_tokens"] = 128
    return headers, body


def events(lines, result):
    """SSE dispatch happens at a blank line. An unfinished frame at EOF is discarded."""
    data = []
    for line in lines:
        if not line:
            if data:
                yield "\n".join(data)
                data.clear()
        elif line.startswith(":"):
            result["comments"] += 1
            if line[1:].strip().lower() == "keepalive":
                result["keepalives"] += 1
        elif line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))


def parse_event(protocol: str, event: dict) -> tuple[str, bool]:
    """Return visible text and a successful stop signal for a single text-only turn."""
    kind = event.get("type")
    if event.get("error") or kind in ("error", "response.failed", "response.incomplete"):
        raise ValueError
    if protocol == "chat":
        choices = event["choices"]
        if choices == [] and event.get("usage"):
            return "", False
        choice = choices[0]
        reason = choice.get("finish_reason")
        if reason not in (None, "stop"):
            raise ValueError
        return choice["delta"].get("content") or "", reason == "stop"
    if protocol == "responses":
        if kind == "response.output_text.delta":
            return event["delta"], False
        if kind == "response.completed":
            if event["response"]["status"] != "completed":
                raise ValueError
            return "", True
        if not kind.startswith("response."):
            raise ValueError
        return "", False
    if protocol == "messages":
        if kind == "content_block_delta" and event["delta"]["type"] == "text_delta":
            return event["delta"]["text"], False
        if kind == "message_delta" and event["delta"].get("stop_reason") not in (None, "end_turn", "stop_sequence"):
            raise ValueError
        if not isinstance(kind, str):
            raise ValueError
        return "", kind == "message_stop"
    candidate = event["candidates"][0]
    reason = candidate.get("finishReason")
    if reason not in (None, "STOP"):
        raise ValueError
    parts = candidate.get("content", {}).get("parts", [])
    text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    return text, reason == "STOP"


def validate_stream(protocol, lines, result, start):
    stopped = False
    for data in events(lines, result):
        if data == "[DONE]":
            if protocol == "chat" and stopped:
                break
            raise ValueError
        text, end = parse_event(protocol, json.loads(data))
        if not isinstance(text, str) or (stopped and text):
            raise ValueError
        if text.strip() and result["ttft_ms"] is None:
            result["ttft_ms"] = round((perf_counter() - start) * 1000, 2)
        if end:
            if protocol != "chat":
                break
            stopped = True
    else:
        result["error"] = "incomplete_stream"
        return
    if result["ttft_ms"] is None:
        result["error"] = "missing_text"
    else:
        result["valid"] = True


def probe(client, protocol, url, headers, body):
    import httpx

    result = {"protocol": protocol, "status": None, "valid": False, "ttft_ms": None,
              "comments": 0, "keepalives": 0}
    start = perf_counter()
    try:
        with client.stream("POST", url, headers=headers, json=body) as response:
            result["status"] = response.status_code
            mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if not response.is_success:
                result["error"] = "http_status"
            elif mime != "text/event-stream":
                result["error"] = "expected_sse"
            else:
                validate_stream(protocol, response.iter_lines(), result, start)
    except httpx.HTTPError as exc:
        result["error"] = type(exc).__name__
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
        result["error"] = "invalid_event"
    result["latency_ms"] = round((perf_counter() - start) * 1000, 2)
    return result


def main(argv=None) -> int:
    matrix = json.loads(MATRIX.read_text(encoding="utf-8"))
    protocols = matrix["protocols"]
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline-matrix", action="store_true", help="No network or key required")
    mode.add_argument("--base-url", help="HTTPS gateway root, optionally including a path prefix")
    parser.add_argument("--format", choices=["json", "md"], default="json", help="Offline format")
    parser.add_argument("--api-key-env", help="Name of the environment variable containing the key")
    parser.add_argument("--protocol", choices=["all", *protocols], default="all")
    parser.add_argument("--auth", choices=["auto", "bearer", "anthropic", "google", "portkey"], default="auto")
    parser.add_argument("--openai-model", default="gpt-4.1-mini", help="Chat and Responses model")
    parser.add_argument("--claude-model", default="claude-sonnet-4-5")
    parser.add_argument("--gemini-model", default="gemini-2.5-flash")
    args = parser.parse_args(argv)
    if args.offline_matrix:
        print(markdown(matrix) if args.format == "md" else json.dumps(matrix, ensure_ascii=False, indent=2))
        return 0
    if args.format != "json":
        parser.error("Live probes emit JSON only")
    base = args.base_url.rstrip("/")
    try:
        url = urlsplit(base)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.port == 0
                or re.search(r"[?#\\\s]", base)):
            raise ValueError
    except ValueError:
        parser.error("Use an HTTPS root without credentials, query or fragment")
    base = re.sub(r"/v1(?:beta)?$", "", base)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", args.api_key_env or ""):
        parser.error("--api-key-env must name an environment variable")
    key = os.getenv(args.api_key_env, "").strip()
    if not key or not key.isascii() or not key.isprintable():
        parser.error("The selected key variable is empty or invalid")
    try:
        import httpx
    except ImportError:
        parser.error("Install httpx for live probes")
    results = []
    with httpx.Client(timeout=60, follow_redirects=False, trust_env=False) as client:
        for protocol, spec in protocols.items():
            if args.protocol not in ("all", protocol):
                continue
            model = {"messages": args.claude_model, "gemini": args.gemini_model}.get(protocol, args.openai_model)
            path = spec["path"].format(model=quote(model, safe=""))
            headers, body = request_spec(protocol, model, key, args.auth)
            results.append(probe(client, protocol, base + path, headers, body))
    print(json.dumps({"results": results}, indent=2))
    return 0 if all(r["valid"] for r in results) else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
