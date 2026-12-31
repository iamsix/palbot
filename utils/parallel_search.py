"""Anonymous Parallel MCP search. Only the search query crosses this boundary."""

import asyncio
from ipaddress import ip_address
import json
import re
from urllib.parse import urlsplit

import aiohttp
import idna

_ENDPOINT = "https://mcp.parallel.ai/mcp?tools=web_search"
_TIMEOUT = 15
_MAX_BYTES = 1024 * 1024
_EVENT_END = re.compile(rb"\r?\n\r?\n")


def _result(data, request_id):
    message = json.loads(data)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        raise ValueError("Invalid JSON-RPC message")
    if "id" not in message and "method" in message:
        return None  # Server notification on the SSE stream.
    if (type(message.get("id")) is not int or message["id"] != request_id
            or "error" in message or not isinstance(message.get("result"), dict)):
        raise ValueError("Invalid JSON-RPC result")
    return message["result"]


async def _read_result(response, request_id):
    if response.content_type not in ("application/json", "text/event-stream"):
        raise ValueError("Unexpected MCP content type")
    if (response.content_length or 0) > _MAX_BYTES:
        raise ValueError("MCP response too large")
    body = bytearray()
    size = 0
    async for chunk in response.content.iter_chunked(16384):
        size += len(chunk)
        if size > _MAX_BYTES:
            raise ValueError("MCP response too large")
        scan = max(0, len(body) - 3)
        body.extend(chunk)
        if response.content_type == "text/event-stream":
            # Stop on the matching event, even if the server keeps the stream open.
            start = 0
            while end := _EVENT_END.search(body, scan):
                data = b"\n".join(line[5:].lstrip() for line in body[start:end.start()].splitlines()
                                  if line.startswith(b"data:"))
                scan = start = end.end()
                if data:
                    result = _result(data, request_id)
                    if result is not None:
                        return result
            if start:
                del body[:start]
    if response.content_type == "application/json":
        result = _result(body, request_id)
        if result is not None:
            return result
    raise ValueError("Missing MCP reply")


async def _call(query):
    headers = {"Accept": "application/json, text/event-stream", "Accept-Encoding": "identity"}
    async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                                     auto_decompress=False) as session:
        async def send(method, params, request_id=None):
            payload = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                payload["id"] = request_id
            async with session.post(_ENDPOINT, json=payload, headers=headers,
                                    allow_redirects=False) as response:
                if request_id is None and response.status in (202, 204):
                    return
                if (response.status != 200 or request_id is None
                        or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                    raise ValueError("MCP request failed")
                if method == "initialize" and "Mcp-Session-Id" in response.headers:
                    sid = response.headers["Mcp-Session-Id"]
                    if not re.fullmatch(r"[!-~]{1,256}", sid):
                        raise ValueError("Invalid session ID")
                    headers["Mcp-Session-Id"] = sid
                return await _read_result(response, request_id)

        info = await send("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "palbot", "version": "1"},
        }, 1)
        version = info.get("protocolVersion")
        if version not in ("2025-03-26", "2025-06-18", "2025-11-25"):
            raise ValueError("Unsupported protocol")
        headers["MCP-Protocol-Version"] = version
        await send("notifications/initialized", {})
        return await send("tools/call", {
            "name": "web_search",
            "arguments": {"objective": query, "search_queries": [query]},
        }, 2)


def _sources(reply):
    if reply.get("isError"):
        raise ValueError("Search tool failed")
    if "structuredContent" in reply:
        data = reply["structuredContent"]
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("Malformed search results")
        return data["results"]
    blocks = reply.get("content")
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("Missing search results")
    items = []
    for block in blocks:
        if (not isinstance(block, dict) or block.get("type") != "text"
                or not isinstance(block.get("text"), str)):
            raise ValueError("Malformed text result")
        text = block["text"]
        try:
            data = json.loads(text)
        except ValueError:
            # Only a block header can supply a citation. Excerpts may quote other URLs.
            lines = iter(line.strip() for line in text.splitlines() if line.strip())
            first = next(lines, "")
            title = ""
            if first.startswith("Title:"):
                title = first[6:].strip()
                first = next(lines, "")
            if not first.startswith("URL:"):
                raise ValueError("Missing source header")
            snippet = " ".join(lines).removeprefix("Excerpts:").strip()
            items.append({"title": title, "url": first[4:].strip(), "snippet": snippet})
        else:
            if isinstance(data, dict) and isinstance(data.get("results"), list):
                items.extend(data["results"])
            elif isinstance(data, dict) and "url" in data:
                items.append(data)
            else:
                raise ValueError("Malformed search results")
    return items


def _valid_url(url):
    if (not isinstance(url, str) or len(url) > 2048
            or re.search(r'[\s\x00-\x1f\x7f\\<>"\u200b]|%(?![a-fA-F0-9]{2})', url)):
        return False
    try:
        parts = urlsplit(url)
        # Check the original authority too: hostname alone loses empty userinfo
        # and can ignore trailing junk following a bracketed address.
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0
                or not re.fullmatch(r"(?:\[[a-fA-F0-9:.]+\]|[^:@%\[\]]+)(?::[0-9]{1,5})?", parts.netloc)):
            return False
        host = parts.hostname
        if ":" in host or re.fullmatch(r"[0-9.]+", host):
            return ip_address(host).is_global
        domain = idna.encode(host, std3_rules=True).rstrip(b".")
        return b"." in domain and not re.fullmatch(rb"(?:[0-9]+|0x[0-9a-f]*)", domain.rsplit(b".", 1)[1])
    except ValueError:
        return False


def _clean(value):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split()).replace("<", "&lt;").replace(">", "&gt;")


async def parallel_search(query: str, max_tokens: int) -> str:
    if not query.strip() or max_tokens <= 0:
        return ""
    async with asyncio.timeout(_TIMEOUT):
        items = _sources(await _call(query.strip()))
    if not items:
        return ""

    # Both providers estimate four characters per token. Reserve whole URLs
    # and the wrapper first, then share the remaining space between excerpts.
    prefix, suffix = "<web_search_results>\n", "\n</web_search_results>"
    remaining = max_tokens * 4 - len(prefix) - len(suffix)
    sources = []
    for item in items:
        if not isinstance(item, dict) or not _valid_url(item.get("url")):
            continue
        title = _clean(item.get("title"))[:160]
        header = f"[Source {len(sources)+1}] {title}\nURL: {item['url']}\nSnippet: "
        cost = len(header) + (2 if sources else 0)
        if cost > remaining:
            break
        remaining -= cost
        excerpts = item.get("excerpts")
        snippet = (" ".join(_clean(s) for s in excerpts) if isinstance(excerpts, list)
                   else _clean(item.get("snippet")))
        sources.append((header, snippet))
        if len(sources) == 5:
            break
    if not sources:
        raise ValueError("No usable sources")
    limit = min(1600, remaining // len(sources))
    return prefix + "\n\n".join(h + s[:limit] for h, s in sources) + suffix
