"""Select the public origin and check the allowed provider routes."""

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import socket
import ssl
import time
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException

from aiohttp import (
    ClientConnectorDNSError,
    ClientError,
    ClientResponseError,
    ClientSession,
    ClientTimeout,
    web,
)

from . import bootstrap, funnel, settings
from .bootstrap import COMMAND
from .host import private_file, require, until

RENEW = (
    f"The temporary tunnel has expired. Run {COMMAND} stop, then "
    f"{COMMAND} setup and update both URLs in Linear."
)
WEBHOOK = "/webhooks/linear"
CALLBACK = settings.CALLBACK
DOMAIN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
ADDRESS_WAIT = 45
TUNNEL_WAIT = 120
HANDOVER_WAIT = 20
RETRY_INTERVAL = 2


def temporary(redirect):
    return bool(DOMAIN.fullmatch(redirect.removesuffix(CALLBACK)))


def socket_path(target, redirect):
    if temporary(redirect):
        return target.state / "public.sock"
    if funnel.selected(target, redirect):
        return target.state / funnel.SOCKET
    return None


def current(services):
    if services.running("tunnel"):
        return json.loads(services.record("tunnel").read_text()).get("redirect")
    return None


def expired(services, redirect):
    return temporary(redirect) and current(services) != redirect


def tunnel(services):
    target = services.target
    tool = bootstrap.install("cloudflared")
    config = target.state / "quick.yml"
    service = json.dumps("unix:" + str(target.state / "public.sock"))
    settings.save(
        config,
        f"""ingress:
  - path: ^/(oauth/callback|webhooks/linear|webhooks/github)$
    service: {service}
  - service: http_status:404
""",
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # --url selects Quick Tunnel mode. The two explicit ingress rules take
    # precedence. Fall back to a closed port, never the default HTTP server.
    services.launch(
        "tunnel",
        [
            tool,
            "tunnel",
            "--config",
            config,
            "--no-autoupdate",
            "--metrics",
            f"127.0.0.1:{port}",
            "--management-diagnostics=false",
            "--url",
            "http://127.0.0.1:1",
        ],
        {"HOME": str(target.state), "PATH": "/usr/bin:/bin"},
        target.state,
    )

    def address():
        require(
            services.running("tunnel"),
            "Cloudflare tunnel exited. Check outbound access or use a stable hostname.",
        )
        connection = HTTPConnection("127.0.0.1", port, timeout=1)
        try:
            connection.request("GET", "/quicktunnel")
            response = connection.getresponse()
            name = json.loads(response.read(1024)).get("hostname")
            if response.status == 200 and isinstance(name, str):
                origin = "https://" + name.removeprefix("https://")
                if DOMAIN.fullmatch(origin):
                    return origin + CALLBACK
        except (OSError, ValueError, AttributeError, HTTPException):
            return None
        finally:
            connection.close()

    target.progress(
        f"Waiting for Cloudflare to assign a public address (up to {ADDRESS_WAIT} seconds)…"
    )
    redirect = until(
        address,
        ADDRESS_WAIT,
        "No temporary URL yet. Check Cloudflare connectivity or use a stable hostname.",
    )
    record = services.record("tunnel")
    settings.save(
        record, json.dumps({**json.loads(record.read_text()), "redirect": redirect})
    )
    return redirect


def probe_app(token, body, signature):
    async def probe(request):
        if request.method == "POST" and (
            request.headers.get("Linear-Signature") != signature
            or request.headers.get("Linear-Delivery") != "setup"
            or await request.read() != body
        ):
            raise web.HTTPUnauthorized()
        return web.Response(
            headers={"X-Setup-Receipt": token, "Cache-Control": "no-store"}
        )

    app = web.Application(client_max_size=4096, handler_args={"auto_decompress": False})
    app.router.add_get(CALLBACK, probe, allow_head=False)
    app.router.add_post(WEBHOOK, probe)
    return app


async def check_routes(http, origin, token, body, signature, *, linear_only=False):
    routes = [
        ("GET", CALLBACK, 400),
        ("POST", WEBHOOK, 401),
        ("GET", "/health", 404),
        ("GET", "/admin", 404),
        ("GET", "/9p", 404),
        ("GET", WEBHOOK, 404),
        ("POST", CALLBACK, 404),
    ]
    if linear_only:
        routes.append(("POST", "/webhooks/github", 404))
    for method, path, status in routes:
        options = {}
        if method == "POST" and path == WEBHOOK:
            options = {
                "data": body,
                "headers": {"Linear-Signature": signature, "Linear-Delivery": "setup"},
            }
        async with http.request(
            method, origin + path, allow_redirects=False, **options
        ) as response:
            # A gateway can answer before the tunnel reaches the local socket.
            if response.status >= 500:
                response.raise_for_status()
            if status == 404:
                require(
                    response.status in (404, 405),
                    f"Block {method} {path}. Publish only the configured provider routes.",
                )
            elif token:
                require(
                    response.status == 200
                    and response.headers.get("X-Setup-Receipt") == token,
                    f"Check {method} {path}. Preserve the path, signed bytes, delivery and signature headers.",
                )
            else:
                require(
                    response.status == status,
                    f"Check {method} {path} and the running receiver.",
                )


@asynccontextmanager
async def temporary_site(app, path):
    """Serve only setup routes. Never replace the active receiver's Unix socket."""
    from .bridge import state

    with state.channel(path.parent, "writer") if path else nullcontext():
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        bound = None
        try:
            site = (
                web.UnixSite(runner, str(path))
                if path
                else web.TCPSite(runner, "127.0.0.1", 8787)
            )
            try:
                await site.start()
            except OSError:
                raise ValueError(
                    "Cannot bind setup. Check the private socket or free 127.0.0.1:8787."
                ) from None
            if path:
                bound = path.lstat()
            yield
        finally:
            await runner.cleanup()
            # asyncio before 3.13 leaves the socket behind.
            if bound:
                with suppress(FileNotFoundError):
                    if os.path.samestat(bound, path.lstat()):
                        path.unlink()


def _connection_failure(error):
    if isinstance(error, ClientConnectorDNSError):
        return "DNS lookup failed"
    if isinstance(error, ssl.SSLError):
        return "TLS handshake failed"
    if isinstance(error, ClientResponseError):
        return f"Public endpoint returned HTTP {error.status}"
    if isinstance(error, TimeoutError):
        return "HTTPS request timed out"
    return "Could not connect over HTTPS"


class TunnelUnavailable(ValueError):
    """Only transport failures are retryable during receiver startup."""


async def probe(
    target, redirect, active, *, feedback=False, progress=None, handover=False
):
    origin = redirect.removesuffix(CALLBACK)
    token = None if active else secrets.token_hex(16)
    body = json.dumps({"probe": secrets.token_hex(16)}).encode()
    signature = hmac.digest(secrets.token_bytes(32), body, hashlib.sha256).hex()
    path = socket_path(target, redirect)
    site = (
        nullcontext()
        if active
        else temporary_site(probe_app(token, body, signature), path)
    )
    async with site:
        loop = asyncio.get_running_loop()
        deadline = None
        if handover or (path and not active):
            deadline = loop.time() + (HANDOVER_WAIT if active else TUNNEL_WAIT)
        while True:
            try:
                # Retry with a fresh connection and DNS cache, keeping the same
                # local listener and receipt for the entire check.
                async with (
                    asyncio.timeout_at(deadline),
                    ClientSession(
                        timeout=ClientTimeout(total=5), auto_decompress=False
                    ) as http,
                ):
                    await check_routes(
                        http,
                        origin,
                        token,
                        body,
                        signature,
                        linear_only=bool(path) and not feedback,
                    )
                return
            except (ssl.SSLError, ClientError, TimeoutError) as error:
                reason = _connection_failure(error)
            if deadline is None:
                raise ValueError(
                    f"HTTPS verification failed. {reason}. Check DNS, TLS certificates and port 443."
                )
            remaining = deadline - loop.time()
            if remaining <= RETRY_INTERVAL:
                raise TunnelUnavailable(f"Automatic retries ended. {reason}.")
            if progress:
                progress(f"{reason} · retrying", math.ceil(remaining))
            await asyncio.sleep(RETRY_INTERVAL)


class MissingGithubRoute(ValueError):
    """The public endpoint rejected POST before validating the signature."""


async def github_ping(redirect, signing, *, closed=False):
    body = json.dumps({"probe": secrets.token_hex(16)}).encode()
    headers = {
        "X-GitHub-Event": "ping",
        "X-GitHub-Delivery": "setup",
        "X-Hub-Signature-256": "sha256="
        + hmac.digest(signing.encode(), body, hashlib.sha256).hex(),
        "Content-Type": "application/json",
    }
    url = redirect.removesuffix(CALLBACK) + "/webhooks/github"
    # A generic 200 alone does not establish that signatures are checked.
    tests = [(body + b" ", 401, "altered"), (body, 200, "signed")]
    if closed:
        tests = [(body + b" ", 404, "disabled")]
    try:
        async with ClientSession(timeout=ClientTimeout(total=5)) as http:
            for data, expected, label in tests:
                async with http.post(
                    url, data=data, headers=headers, allow_redirects=False
                ) as response:
                    status = response.status
                    if status == expected:
                        continue
                    # Never display arbitrary headers, bodies or redirect locations.
                    server = (
                        " (Caddy)"
                        if response.headers.get("Server", "").lower() == "caddy"
                        else ""
                    )
                    detail = (
                        f"POST /webhooks/github returned HTTP {status}{server} "
                        f"for the {label} request. Expected HTTP {expected}."
                    )
                    if status in (404, 405) and not closed:
                        raise MissingGithubRoute(detail)
                    if status == 401 and expected == 200:
                        detail += " Check the receiver secret and preserve the raw body and X-Hub-Signature-256."
                    elif status >= 500:
                        detail += " Check the proxy connection to the receiver."
                    elif 300 <= status < 400:
                        detail += " Forward the webhook without redirects."
                    elif expected == 401 and 200 <= status < 300:
                        detail += " The endpoint accepted an altered request. Check signature enforcement."
                    raise ValueError(detail)
    except (ssl.SSLError, ClientError, TimeoutError) as error:
        raise ValueError(
            f"POST /webhooks/github failed. {_connection_failure(error)}."
        ) from None
    return True


def last_check(target, redirect, signing):
    receipt = target.state / "github-route.checked"
    private_file(receipt)
    if (
        receipt.exists()
        and receipt.read_text()
        == hmac.digest(signing.encode(), redirect.encode(), "sha256").hex()
    ):
        return "Route checked " + time.strftime(
            "%Y-%m-%d %H:%M UTC", time.gmtime(receipt.stat().st_mtime)
        )
    return "Route needs verification"


def clear_check(target):
    (target.state / "github-route.checked").unlink(missing_ok=True)


def record_check(target, redirect, signing):
    settings.save(
        target.state / "github-route.checked",
        hmac.digest(signing.encode(), redirect.encode(), "sha256").hex(),
    )


def verify(
    target, redirect, *, active=False, feedback=False, progress=None, handover=False
):
    require(
        settings.validate("endpoint", redirect.removesuffix(CALLBACK)) == redirect,
        f"Check the HTTPS hostname in {COMMAND} configure.",
    )
    funnel.check(target, redirect)
    options = {"handover": True} if handover else {}
    asyncio.run(
        probe(target, redirect, active, feedback=feedback, progress=progress, **options)
    )


def github_routes(original, template, enable):
    # Match the entire allowlist tail. The Funnel listener can differ from
    # the public HTTPS template. Never rewrite a customized route or upstream.
    lines = original.splitlines(keepends=True)
    reference = template.splitlines()
    start = reference.index("\t@callback {")
    first = reference.index("\t# @github {")
    end = reference.index("\thandle {")
    offset = len(lines) - len(reference)
    if offset + start < 0:
        return None
    prefix = lines[: offset + start]
    if sum(line.startswith("}") for line in prefix) > 1:
        return None
    for i in range(start, len(reference)):
        expected = reference[i].strip()
        line = lines[i + offset]
        if first <= i < end:
            directive = expected.removeprefix("# ")
            if line.strip() != (expected if enable else directive.strip()):
                return None
            indent = line[: len(line) - len(line.lstrip())]
            if enable:
                lines[i + offset] = indent + line.lstrip().removeprefix("# ")
            else:
                lines[i + offset] = reference[i] + "\n"
        elif line.strip() != expected:
            return None
    return "".join(lines)


@dataclass(frozen=True)
class Proxy:
    redirect: str

    def validate(self):
        origin = self.redirect.removesuffix(CALLBACK)
        require(
            settings.validate("endpoint", origin) == self.redirect,
            "Check the HTTPS hostname.",
        )
        require(not temporary(self.redirect), "Choose a permanent hostname.")

    def write(self, target, *, feedback=False):
        require(
            not funnel.selected(target, self.redirect),
            "This address belongs to the guided Funnel. Choose a different hostname.",
        )
        proxy = target.state / "Caddyfile"
        template = (target.bundle / "deploy/Caddyfile").read_text()
        if feedback:
            template = github_routes(template, template, True)
            require(template, "Check the bundled GitHub proxy template.")
        hostname = self.redirect.removesuffix(CALLBACK).removeprefix("https://")
        settings.save(proxy, template.replace("ansi.example.org", hostname))
        return proxy
