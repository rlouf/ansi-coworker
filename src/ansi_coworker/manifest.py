"""GitHub App registration through a short-lived, loopback-only browser form."""

import asyncio
import html
import json
import re
import secrets
import socket
from dataclasses import asdict, dataclass

from aiohttp import web

from . import settings
from .github_app import App, api, app_jwt
from .host import require
from .install import private_file

EVENTS = ["issue_comment", "pull_request_review_comment", "pull_request_review"]
PERMISSIONS = {"contents": "write", "pull_requests": "write", "issues": "read"}
HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action https://github.com; base-uri 'none'; frame-ancestors 'none'",
}


def form(organization, callback, nonce, hook):
    require(
        not organization or re.fullmatch(r"[a-zA-Z0-9-]{1,39}", organization),
        "Enter an organization login or leave it blank for your account.",
    )
    owner = "/organizations/" + organization if organization else ""
    manifest = {
        "name": "ansi-coworker-" + secrets.token_hex(4),
        "url": "https://github.com/rlouf/ansi-coworker",
        "public": False,
        "redirect_url": callback,
        "default_permissions": PERMISSIONS,
        "default_events": EVENTS if hook else [],
    }
    if hook:
        manifest["hook_attributes"] = {"url": hook, "active": True}
    data = html.escape(json.dumps(manifest), quote=True)
    account = f"@{organization}" if organization else "your personal account"
    feedback = (
        f"Send signed PR feedback to <code>{html.escape(hook)}</code>"
        if hook
        else "PR feedback is off"
    )
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect ansi-coworker to GitHub</title>
<style>
body {{background:#17181b;color:#f5f4f1;font:1rem/1.6 system-ui;margin:10vh auto;max-width:34rem;padding:1.5rem}}
code {{color:#ffaf5f;overflow-wrap:anywhere}}
h1 {{line-height:1.2}}
button {{background:#ffaf5f;color:#17181b;font:inherit;font-weight:650;border:0;border-radius:.45rem;padding:.65rem 1.15rem;cursor:pointer}}
button:hover {{background:#ffd096}}
</style>
<main><code>ansi-coworker / GitHub</code>
<h1>Register a private GitHub App</h1>
<p>Review these permissions for <strong>{account}</strong> on GitHub.
You’ll choose repositories when you install the app.</p>
<ul><li>Read and write repository contents and pull requests</li>
<li>Read issues</li><li>{feedback}</li></ul>
<p>After approval, return to the terminal to finish setup.</p>
<form action="https://github.com{owner}/settings/apps/new?state={nonce}" method="post">
<input type="hidden" name="manifest" value="{data}">
<button type="submit">Continue to GitHub</button></form></main></html>"""


def registration_app(host, ticket, nonce, organization, hook, result):
    page = form(organization, "http://" + host + "/callback", nonce, hook)

    async def start(request):
        if request.host != host or result.done():
            raise web.HTTPNotFound()
        return web.Response(
            text=page,
            content_type="text/html",
            headers=HEADERS,
        )

    async def callback(request):
        query = request.query
        codes = query.getall("code", [])
        if (
            request.host != host
            or result.done()
            or query.getall("state", []) != [nonce]
            or len(codes) != 1
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", codes[0])
        ):
            return web.Response(status=400, headers=HEADERS)
        result.set_result(codes[0])
        return web.Response(
            text="Return to the terminal to install the App and choose repositories.",
            headers=HEADERS,
        )

    app = web.Application()
    app.router.add_get("/" + ticket, start, allow_head=False)
    app.router.add_get("/callback", callback, allow_head=False)
    return app


async def register(organization, hook):
    from . import ui

    ticket, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    result = asyncio.get_running_loop().create_future()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        host = f"127.0.0.1:{port}"
        runner = web.AppRunner(
            registration_app(host, ticket, nonce, organization, hook, result),
            access_log=None,
        )
        await runner.setup()
        try:
            await web.SockSite(runner, sock).start()
            ui.note(
                "Open the private link on this computer and approve the app on GitHub. It expires in ten minutes."
            )
            ui.note(
                f"Over SSH, forward port {port} first with -L {port}:127.0.0.1:{port}."
            )
            ui.private_link(f"http://{host}/{ticket}")
            try:
                return await asyncio.wait_for(result, 600)
            except TimeoutError:
                raise ValueError(
                    "Registration timed out. Repeat setup --github."
                ) from None
        finally:
            await runner.cleanup()


@dataclass(frozen=True, repr=False)
class Registration:
    app_id: str
    slug: str
    hook: str
    signing: str

    def key(self, target):
        return target.state / f"github-app-{self.app_id}.pem"

    def validate(self, config):
        require(
            isinstance(self.app_id, str)
            and re.fullmatch("[1-9][0-9]{0,18}", self.app_id)
            and isinstance(self.slug, str)
            and re.fullmatch("[a-zA-Z0-9-]+", self.slug),
            "Check the GitHub App registration.",
        )
        require(
            not self.hook
            or (
                isinstance(self.signing, str)
                and self.signing.isprintable()
                and len(self.signing) >= 20
                and self.signing not in (config.secret, config.signing)
            ),
            "GitHub did not provide a separate webhook secret. Check the App webhook.",
        )
        require(self.hook or not self.signing, "Unexpected GitHub webhook credentials.")


def pending(target):
    return target.state / "github-app.pending"


def exchange(target, config, code, hook):
    require(re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", code), "Invalid registration code.")
    response = api(None, f"/app-manifests/{code}/conversions", {})
    require(isinstance(response, dict), "Invalid GitHub App registration.")
    reg = Registration(
        str(response.get("id")),
        response.get("slug"),
        hook,
        response.get("webhook_secret") if hook else "",
    )
    reg.validate(config)
    pem = response.get("pem")
    require(
        isinstance(pem, str)
        and pem.startswith(
            ("-----BEGIN RSA PRIVATE KEY-----", "-----BEGIN PRIVATE KEY-----")
        ),
        "GitHub did not provide an App key.",
    )
    key = reg.key(target)
    require(
        not key.exists() and not key.is_symlink(),
        "GitHub App key already exists. Reuse the saved installation.",
    )
    settings.save(key, pem)
    settings.save(pending(target), json.dumps(asdict(reg)))
    return reg


def create(target, config):
    from . import ui, wizard

    marker = pending(target)
    private_file(marker)
    origin = config.redirect.removesuffix(settings.CALLBACK)
    if marker.exists():
        try:
            reg = Registration(**json.loads(marker.read_text()))
        except (ValueError, TypeError):
            raise ValueError(
                "Check the private github-app.pending registration."
            ) from None
        reg.validate(config)
        ui.ok(f"Resuming GitHub App {reg.slug}")
    else:
        ui.heading("Register a private GitHub App")
        ui.note(
            "GitHub will create an App and generate a private key. Setup saves the key and any signing secret privately on this host so you can resume."
        )
        ui.rows(
            [
                ("Contents", "Read and write"),
                ("Pull requests", "Read and write"),
                ("Issues", "Read only"),
            ]
        )
        organization = ui.ask("Organization login, or Enter for your personal account")
        require(
            not organization or re.fullmatch("[a-zA-Z0-9-]{1,39}", organization),
            "Use the organization login without a URL.",
        )
        ui.note(
            "PR feedback lets one trusted reviewer wake ansi on linked drafts and request follow-up commits. Pushes can trigger CI."
        )
        feedback = (
            ui.ask("PR feedback (1 on, 2 off)", choices=["1", "2"], default="1") == "1"
        )
        hook = origin + "/webhooks/github" if feedback else ""
        if hook:
            ui.value("GitHub will send signed events here", hook)
        require(
            wizard.confirm("Register this App in your browser and save its key here?"),
            "Registration cancelled.",
        )
        code = asyncio.run(register(organization, hook))
        reg = exchange(target, config, code, hook)
    if reg.hook and reg.hook != origin + "/webhooks/github":
        ui.value(
            "Update the GitHub App webhook before continuing",
            origin + "/webhooks/github",
        )
    key = reg.key(target)
    private_file(key)
    ui.value(
        "Install the app on GitHub and select repositories",
        f"https://github.com/apps/{reg.slug}/installations/new",
    )
    while True:
        ui.ask("Press Enter after installation")
        records = api(app_jwt(reg.app_id, str(key)), "/app/installations?per_page=100")
        require(isinstance(records, list), "Could not read the App installations.")
        available = [
            record
            for record in records
            if isinstance(record, dict)
            and str(record.get("app_id")) == reg.app_id
            and not record.get("suspended_at")
        ]
        if available:
            require(
                len(available) == 1,
                "Multiple installations found. Choose the existing App option to select one.",
            )
            return App(reg.app_id, str(available[0].get("id")), str(key)), reg.signing
        require(
            wizard.confirm("No installation found. Check again?"),
            "Registration saved. Resume with ./ansi-coworker setup --github.",
        )
