"""Select the public origin and check the allowed provider routes."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import ssl
import time
from contextlib import asynccontextmanager, nullcontext, suppress
from http.client import HTTPConnection, HTTPException

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from . import bootstrap, funnel, settings
from .host import require, until

RENEW = (
    "The temporary tunnel has expired. Run ./ansi-coworker stop, then "
    "./ansi-coworker setup and update both URLs in Linear."
)
WEBHOOK = "/webhooks/linear"
CALLBACK = settings.CALLBACK
DOMAIN = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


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

    redirect = until(
        address,
        45,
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


async def probe(target, redirect, active):
    from . import github_connection

    connection = github_connection.load(target) if active else None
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
    async with (
        site,
        ClientSession(timeout=ClientTimeout(total=5), auto_decompress=False) as http,
    ):
        deadline = time.monotonic() + (30 if path and not active else 0)
        while True:
            try:
                await check_routes(
                    http,
                    origin,
                    token,
                    body,
                    signature,
                    linear_only=bool(path) and not (connection and connection.signing),
                )
                return
            except (ssl.SSLError, ClientError, TimeoutError, ValueError) as error:
                if time.monotonic() < deadline:
                    await asyncio.sleep(1)
                    continue
                if isinstance(error, ValueError):
                    raise
                raise ValueError(
                    "HTTPS verification failed. Check DNS, TLS certificates and port 443."
                ) from None


async def github_ping(redirect, signing):
    body = json.dumps({"probe": secrets.token_hex(16)}).encode()
    headers = {
        "X-GitHub-Event": "ping",
        "X-GitHub-Delivery": "setup",
        "X-Hub-Signature-256": "sha256="
        + hmac.digest(signing.encode(), body, hashlib.sha256).hex(),
        "Content-Type": "application/json",
    }
    async with ClientSession(timeout=ClientTimeout(total=5)) as http:
        url = redirect.removesuffix(CALLBACK) + "/webhooks/github"
        # A proxy can return a generic 200 for unrecognized paths.
        for data, status in ((body + b" ", 401), (body, 200)):
            async with http.post(
                url, data=data, headers=headers, allow_redirects=False
            ) as response:
                if response.status != status:
                    return False
        return True


def last_check(target, redirect, signing):
    from .install import private_file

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


def record_check(target, redirect, signing):
    settings.save(
        target.state / "github-route.checked",
        hmac.digest(signing.encode(), redirect.encode(), "sha256").hex(),
    )


def check_github(redirect, signing, *, target):
    from . import ui

    receipt = target.state / "github-route.checked"
    try:
        if asyncio.run(github_ping(redirect, signing)):
            record_check(target, redirect, signing)
            ui.ok("Signed GitHub webhook reached the receiver")
            return True
    except (ClientError, TimeoutError):
        pass
    receipt.unlink(missing_ok=True)
    ui.warn("GitHub reads are available, but the webhook check failed.")
    if temporary(redirect):
        ui.note(
            "For an older tunnel, run ./ansi-coworker stop and repeat setup. Update both Linear URLs and the GitHub webhook URL."
        )
    else:
        ui.note(
            "Check POST /webhooks/github in your HTTPS proxy, then retry setup --github."
        )
    return False


def verify(target, redirect, *, active=False):
    require(
        settings.validate("endpoint", redirect.removesuffix(CALLBACK)) == redirect,
        "Check the HTTPS hostname in ./ansi-coworker configure.",
    )
    funnel.check(target, redirect)
    target.progress("Checking HTTPS, webhook signatures and private routes…")
    asyncio.run(probe(target, redirect, active))
    target.progress("Both Linear routes verified")


def choose(services, previous):
    from . import ui, wizard

    active = services.running("receiver")
    redirect = previous
    if previous and expired(services, previous):
        require(not active, RENEW)
        ui.warn(
            "Your temporary URL expired. Update BOTH URLs in your Linear app after this step."
        )
        redirect = None
    elif previous and not active:
        if wizard.confirm(
            f"Change the public endpoint from {previous.removesuffix(CALLBACK)}?"
        ):
            redirect = None
        elif funnel.selected(services.target, previous):
            redirect = funnel.setup(services.target)

    while not redirect:
        ui.heading("How should Linear reach this computer?")
        recommended = funnel.available(services.target)
        if recommended:
            ui.ok("Tailscale detected. Use Funnel for a stable public address.")
        else:
            ui.note(
                "Linear needs a public HTTPS address. For a quick trial with test data, choose 2. Use 3 if you already have a domain and proxy."
            )
        choice = ui.menu(
            "Public endpoint",
            [
                (
                    "Tailscale Funnel",
                    "Stable URL with a Tailscale account",
                    "For everyday use, choose Funnel if your tailnet allows it. On macOS it needs the open-source tailscaled daemon.",
                ),
                (
                    "Cloudflare Quick Tunnel",
                    "Temporary URL for testing, no account needed",
                    "For a quick trial, use test data. Cloudflare sees traffic and the URL changes when the tunnel restarts.",
                ),
                (
                    "My own HTTPS hostname",
                    "Use your domain and reverse proxy",
                    "Choose your own hostname if you control DNS and a reverse proxy. Setup provides a Caddy template.",
                ),
            ],
            default="1" if recommended else None,
        )
        if choice == "1":
            try:
                redirect = funnel.setup(services.target)
            except (ValueError, OSError) as exc:
                ui.warn(str(exc))
                ui.note(
                    "Fix Tailscale and retry, choose a different endpoint or press Ctrl-C to pause."
                )
        elif choice == "2":
            ui.heading("Cloudflare Quick Tunnel")
            ui.warn("The public URL changes each time you restart the tunnel.")
            ui.note(
                "Cloudflare terminates HTTPS and can see OAuth callbacks and webhook content. Use test data."
            )
            ui.note("Terms at https://www.cloudflare.com/website-terms/")
            require(
                wizard.confirm(
                    "Install cloudflared privately and open this public tunnel?"
                ),
                "No tunnel opened.",
            )
            ui.busy("Opening a temporary tunnel…")
            redirect = tunnel(services)
        elif choice == "3":
            ui.note(wizard.HINTS["endpoint"])
            while True:
                try:
                    redirect = settings.validate(
                        "endpoint", wizard.read_answer("endpoint")
                    )
                    require(not temporary(redirect), "Choose a permanent hostname.")
                    require(
                        not funnel.selected(services.target, redirect),
                        "This address belongs to the guided Funnel. Choose a different hostname.",
                    )
                    break
                except ValueError as exc:
                    ui.warn(str(exc))
            proxy = services.target.state / "Caddyfile"
            template = (services.target.checkout / "deploy/Caddyfile").read_text()
            hostname = redirect.removesuffix(CALLBACK).removeprefix("https://")
            settings.save(proxy, template.replace("ansi.example.org", hostname))
            ui.value("Caddy template for your proxy", proxy)
            ui.note(
                "Route only GET /oauth/callback and POST /webhooks/linear to 127.0.0.1:8787."
            )
            ui.ask("Press Enter when DNS and HTTPS are ready")
    if previous and redirect != previous and not temporary(previous):
        ui.warn("Update BOTH URLs in your Linear app after this step.")
    while True:
        try:
            verify(services.target, redirect, active=active)
            return redirect
        except ValueError as exc:
            ui.warn(str(exc))
            if funnel.selected(services.target, redirect):
                ui.note("New Funnel DNS records can take up to 10 minutes to appear.")
            if not wizard.confirm("Retry the public route check?"):
                raise
