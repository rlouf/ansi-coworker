"""Scope GitHub's official stdio MCP server to one repository and live request."""

import asyncio
import os
import re
import sqlite3
import stat
from contextlib import asynccontextmanager, closing

from mcp import ClientSession, McpError, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from . import state

server = Server("linear-github")
TOOLS = (
    "get_file_contents",
    "get_commit",
    "issue_read",
    "list_pull_requests",
    "pull_request_read",
)


class Unavailable(Exception):
    """Only these operator-safe messages can be sent to the agent."""


def authorize(root, caller):
    """Use caller metadata supplied by ansi, never model arguments."""
    if not isinstance(caller, dict) or caller.get("agent") != "liaison":
        raise Unavailable("This tool requires a Linear liaison.")
    session = caller.get("session_id")
    if not isinstance(session, str) or session != caller.get("root_session_id"):
        raise Unavailable("This tool requires a root Linear session.")
    uri = (root / "bridge.sqlite").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        active = db.execute(
            """
            SELECT request FROM inbox JOIN threads USING(thread) JOIN installation
            WHERE access IS NOT NULL AND started=1 AND stopped=0
            AND event IS NOT NULL AND finished=0
            AND 'agent/liaison/linear-' || org || '-' || issue = ?
            LIMIT 1
        """,
            (session,),
        ).fetchone()
    if not active:
        raise Unavailable("No active Linear request for this session.")
    return active[0]


def repository():
    target = os.environ.get("ANSI_LINEAR_GITHUB_REPO", "")
    if not re.fullmatch(r"[a-zA-Z0-9-]+/(?!\.{1,2}$)[a-zA-Z0-9_.-]+", target):
        raise Unavailable("Set ANSI_LINEAR_GITHUB_REPO to one owner/repository.")
    return target.split("/")


def token(root):
    # Open the file once so a concurrent rotation cannot change what was checked.
    try:
        fd = os.open(root / "github.token", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "r", encoding="ascii") as stream:
            info = os.fstat(fd)
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and not info.st_mode & 0o077
            ):
                value = stream.read().strip()
                if value and value.isprintable() and " " not in value:
                    return value
    except (OSError, UnicodeError):
        pass
    raise Unavailable("Provide a private GitHub token file on the host.")


@asynccontextmanager
async def upstream(root):
    # A fresh child picks up a rotated token and shares no session with other issues.
    params = StdioServerParameters(
        command="github-mcp-server",
        args=["stdio", "--read-only", "--tools", ",".join(TOOLS)],
        env={"GITHUB_PERSONAL_ACCESS_TOKEN": token(root)},
    )
    with open(os.devnull, "w") as log:  # noqa: ASYNC230 - /dev/null doesn't block
        async with (
            asyncio.timeout(30),
            stdio_client(params, errlog=log) as streams,
            ClientSession(*streams) as client,
        ):
            await client.initialize()
            yield client


@server.list_tools()
async def catalog():
    """Use GitHub's tool names, descriptions and schemas, including output schemas."""
    owner, repo = repository()
    try:
        async with upstream(state.directory()) as client:
            tools = (await client.list_tools()).tools
    except (ExceptionGroup, McpError, OSError, ValueError, sqlite3.Error):
        raise Unavailable(
            "Check the github-mcp-server binary and host token."
        ) from None
    allowed = []
    for tool in tools:
        if tool.name in TOOLS and tool.annotations and tool.annotations.readOnlyHint:
            tool.description = (
                f"Use owner={owner} and repo={repo}. {tool.description or ''}"
            )
            tool.inputSchema["additionalProperties"] = False
            allowed.append(tool)
    return allowed


def check_target(name, args):
    owner, repo = repository()
    if name not in TOOLS or (args.get("owner"), args.get("repo")) != (owner, repo):
        raise Unavailable(
            "Only the configured GitHub repository and read tools are available."
        )
    if name == "issue_read" and args.get("method") != "get":
        raise Unavailable("Use issue_read with method get.")
    if name == "pull_request_read" and args.get("method") not in ("get", "get_files"):
        raise Unavailable("Use pull_request_read with method get or get_files.")
    path = args.get("path", "")
    if (
        path
        and path != "/"
        and (
            len(path) > 1024
            or not path.isprintable()
            or re.search(r"[\\%?#]", path)
            or any(part in ("", ".", "..") for part in path.split("/"))
        )
    ):
        raise Unavailable("Use a relative repository path.")
    if "ref" in args or (
        "sha" in args and not re.fullmatch("[a-fA-F0-9]{40}", args["sha"])
    ):
        raise Unavailable("Omit ref and use a full commit SHA.")


def check_result(result):
    if result.isError:
        raise Unavailable("The GitHub read failed. Check access and arguments.")
    if len(result.model_dump_json().encode()) > 256_000:
        raise Unavailable("Request a smaller page or text file.")
    # GitHub sends a file as an embedded resource beside its status message.
    for block in result.content:
        if block.type == "text":
            continue
        if block.type != "resource" or not isinstance(
            block.resource, types.TextResourceContents
        ):
            raise Unavailable("Only inline text files are available.")
        if len(block.resource.text.encode()) > 96_000:
            raise Unavailable("Request a smaller text file.")


@server.call_tool()
async def read(name, arguments):
    try:
        root = state.directory()
        caller = getattr(server.request_context.meta, "ansi", None)
        check_target(name, arguments)
        request = authorize(root, caller)
        async with upstream(root) as client:
            if authorize(root, caller) != request:
                raise Unavailable("The Linear request changed before reading GitHub.")
            result = await client.call_tool(name, arguments)
        if authorize(root, caller) != request:
            raise Unavailable("The Linear request changed while reading GitHub.")
        check_result(result)
        return result
    except (ExceptionGroup, McpError, OSError, ValueError, sqlite3.Error):
        # The SDK turns exceptions into tool errors. Never expose provider diagnostics.
        raise Unavailable(
            "The GitHub read failed. Check the host configuration."
        ) from None


async def run():
    async with stdio_server() as streams:
        await server.run(*streams, server.create_initialization_options())


def main():
    asyncio.run(run())
