"""file_github_issue tool backend: structured bug reports to the bot's repo.

The !glm tool never executes anything — it fills a fixed template and posts
it through the GitHub REST API with a fine-grained PAT scoped to issues.
Duplicate filing is best-effort: a hidden signature comment derived from the
traceback's last frame plus exception type is checked against open issues via
the search API before posting. The search is advisory — a flaky or rate-limited
search never blocks filing.
"""

import hashlib
import re

import aiohttp

TARGET_REPO = "iamsix/palbot"
LABEL = "bot-reported"
_API = "https://api.github.com"
_BASE_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}

_FRAME_RE = re.compile(r'File "(?P<file>[^"]+)", line \d+, in (?P<func>\S+)')
_EXC_RE = re.compile(
    r"^(?P<exc>[A-Za-z_][\w.]*(?:Error|Exception|Exit|Interrupt|Iteration))"
    r"(?::(?P<msg>.*))?$",
    re.M,
)


def bug_signature(error_text: str) -> str:
    """Stable short hash of a bug's identity: the last traceback frame plus
    the exception type when present. Line numbers are excluded so cosmetic
    edits above the frame don't mint a new signature."""
    text = error_text or ""
    frames = _FRAME_RE.findall(text)
    excs = _EXC_RE.findall(text)
    if frames:
        file, func = frames[-1]
        core = f"{file}::{func}"
        if excs:
            core += f"::{excs[-1][0]}"
    elif excs:
        core = excs[-1][0]
    else:
        core = re.sub(r"\s+", " ", text.strip())[:200]
    return hashlib.sha256(core.encode("utf-8")).hexdigest()[:12]


def _code_fence(text: str) -> str:
    """A backtick fence longer than any backtick run in text, so error
    content (which may itself contain ```) can never close the fence early
    and leak the rest of the body as raw markdown."""
    longest = run = 0
    for ch in text:
        run = run + 1 if ch == "`" else 0
        longest = max(longest, run)
    return "`" * max(3, longest + 1)


def build_body(what_happened: str, error: str, repro: str,
               suspected_area: str, ruled_out: str,
               env_lines: list, sig: str) -> str:
    """Render the fixed issue template. All model-supplied text goes in as
    data; the structure around it is constant."""
    def _section(label: str, value: str) -> str:
        value = (value or "").strip()
        return f"## {label}\n{value if value else '_not provided_'}\n"

    env = "\n".join(f"- {line}" for line in env_lines) if env_lines else "_none_"
    fence = _code_fence(error or "")
    return (
        f"{_section('What happened', what_happened)}\n"
        f"## Error\n{fence}\n{(error or '').strip()}\n{fence}\n\n"
        f"{_section('Steps to reproduce', repro)}\n"
        f"{_section('Suspected area', suspected_area)}\n"
        f"{_section('Already ruled out', ruled_out)}\n"
        f"## Environment\n{env}\n\n"
        f"<!-- bug-sig: {sig} -->\n"
    )


def _headers(token: str) -> dict:
    return {**_BASE_HEADERS, "Authorization": f"Bearer {token}"}


async def _post_issue(session, token: str, payload: dict):
    """POST one issue payload; returns (status, parsed-json-or-text)."""
    async with session.post(f"{_API}/repos/{TARGET_REPO}/issues",
                            headers=_headers(token), json=payload) as resp:
        try:
            data = await resp.json(content_type=None)
        except Exception:
            data = await resp.text()
        return resp.status, data


async def find_open_duplicate(session, token: str, sig: str):
    """URL of an open issue already carrying this signature, else None.

    A search failure must never block filing: any non-200, an unparseable
    body, or a transport error all read as 'no duplicate found'.
    """
    query = f"repo:{TARGET_REPO}+is:issue+is:open+%22bug-sig:{sig}%22"
    try:
        async with session.get(f"{_API}/search/issues?q={query}",
                               headers=_headers(token)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    items = data.get("items") or []
    if items:
        return items[0].get("html_url")
    return None


async def create_issue(session, token: str, title: str, body: str):
    """File the issue. Returns (True, html_url) or (False, error_text).

    The bot-reported label is best-effort: a fine-grained PAT may not be
    able to create labels, and a fresh repo may not have the label yet,
    so a 422 mentioning the label retries once without it.
    """
    payload = {"title": title, "body": body, "labels": [LABEL]}
    status, data = await _post_issue(session, token, payload)
    if status == 201 and isinstance(data, dict) and data.get("html_url"):
        return True, data["html_url"]
    if status == 422:
        err = str(data)
        if "label" in err.lower():
            payload.pop("labels", None)
            status, data = await _post_issue(session, token, payload)
            if status == 201 and isinstance(data, dict) and data.get("html_url"):
                return True, data["html_url"]
    if status == 401:
        return False, ("GitHub rejected the token (401). Check the "
                       "github_token setting — it needs issue access to "
                       f"{TARGET_REPO}.")
    if status == 403:
        return False, (f"GitHub forbade the request (403) — the token may "
                       f"lack issue access to {TARGET_REPO}, or the rate "
                       "limit is hit.")
    detail = ""
    if isinstance(data, dict):
        detail = str(data.get("message") or data)[:200]
    return False, f"GitHub API returned {status}: {detail or 'unknown error'}"


async def submit_bug_report(token: str, title: str, error: str,
                            what_happened: str = "", repro: str = "",
                            suspected_area: str = "", ruled_out: str = "",
                            env_lines: list | None = None) -> str:
    """File (or dedupe) a structured bug report; returns the tool-loop
    result string: filed URL, duplicate URL, or an error."""
    title = (title or "").strip()
    error = (error or "").strip()
    if not title:
        return "Error: file_github_issue needs a one-line title."
    if not error:
        return ("Error: file_github_issue needs the verbatim error or "
                "traceback text — pull it from get_bot_logs if you have "
                "not already.")
    # Cap model-supplied field lengths so an over-long paste degrades into a
    # readable issue rather than blowing the GitHub body limit with a 422.
    title = title[:256]
    error = error[:30000]
    what_happened = (what_happened or "")[:4000]
    repro = (repro or "")[:4000]
    suspected_area = (suspected_area or "")[:2000]
    ruled_out = (ruled_out or "")[:2000]
    sig = bug_signature(error)
    timeout = aiohttp.ClientTimeout(total=30)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            dup = await find_open_duplicate(session, token, sig)
            if dup:
                return (f"This crash is already reported as an open issue: "
                        f"{dup} — not filing a duplicate.")
            body = build_body(what_happened, error, repro, suspected_area,
                              ruled_out, env_lines or [], sig)
            ok, result = await create_issue(session, token, title, body)
            if ok:
                return f"Filed issue: {result}"
            return f"Error: {result}"
    except (aiohttp.ClientError, TimeoutError) as e:
        return f"Error: could not reach the GitHub API: {e}"


# Dummy setup since this is a helper module, not a cog. palbot.py auto-loads
# every module in modules/ as an extension and load_extension requires a
# setup function, so without this the loader records a failure on every start.
async def setup(bot):
    pass
