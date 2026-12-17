"""Present the public endpoint choices and request approval for each change."""

import sys

from . import funnel, operations, routing, settings, ui, wizard
from .host import require
from .settings import CALLBACK


def setup_funnel(target):
    ui.heading("Tailscale Funnel")
    if sys.platform == "darwin":
        ui.note(
            "Funnel needs open-source tailscaled on macOS for Unix socket forwarding."
        )
    current = operations.inspect(target, model=False)
    try:
        route = funnel.inspect(target)
    except funnel.SignInRequired:
        ui.note(
            "Follow Tailscale's sign-in link in your browser to connect this host to your tailnet."
        )
        login = operations.plan(current, operations.Action.LOGIN)
        if not ui.confirm("Run sudo tailscale up now?"):
            raise
        operations.apply(login, approved=True)
        route = funnel.inspect(target)
    redirect = route.redirect
    if route.ready and funnel.selected(target, redirect):
        return redirect
    change = operations.plan(current, route)
    ui.value("Public HTTPS address", redirect.removesuffix(settings.CALLBACK))
    ui.value("Private socket", target.state / funnel.SOCKET)
    ui.warn("Anyone on the internet can reach the Linear callback and signed webhook.")
    ui.note(
        "Funnel persists across reboots. Stopping ansi closes its private socket but leaves Funnel configured."
    )
    if not route.ready:
        ui.note(
            "Tailscale may ask for approval to enable HTTPS and allow Funnel for all tailnet members."
        )
        require(
            ui.confirm(
                "Use sudo to publish this private socket with Tailscale Funnel?"
            ),
            "Funnel setup cancelled.",
        )
    else:
        require(
            ui.confirm("Use this existing public Funnel for ansi?"),
            "Funnel setup cancelled.",
        )
    return operations.apply(change, approved=True)


def choose(services, previous, *, persistent=False):
    active = services.running("receiver")
    redirect = previous
    if previous and persistent and routing.temporary(previous):
        require(not active, "Stop the temporary tunnel before changing the endpoint.")
        ui.warn(
            "Always on needs a stable address. Update both URLs in your Linear app."
        )
        redirect = None
    elif previous and routing.expired(services, previous):
        require(not active, routing.RENEW)
        ui.warn(
            "Your temporary URL expired. Update BOTH URLs in your Linear app after this step."
        )
        redirect = None
    elif previous and not active:
        if ui.confirm(
            f"Change the public endpoint from {previous.removesuffix(CALLBACK)}?"
        ):
            redirect = None
        elif funnel.selected(services.target, previous):
            redirect = setup_funnel(services.target)

    while not redirect:
        ui.heading("How should Linear reach this computer?")
        recommended = funnel.available(services.target)
        if persistent:
            ui.note(
                "Always on needs a stable address. Quick Tunnels change URL on restart."
            )
        elif recommended:
            ui.ok("Tailscale detected. Use Funnel for a stable public address.")
        else:
            ui.note(
                "Linear needs a public HTTPS address. For a quick trial with test data, choose 2. Use 3 if you already have a domain and proxy."
            )
        options = [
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
        ]
        if persistent:
            options.pop(1)
        choice = ui.menu(
            "Public endpoint",
            options,
            default="1" if recommended else None,
        )
        if choice == "1":
            try:
                redirect = setup_funnel(services.target)
            except (ValueError, OSError) as exc:
                ui.warn(str(exc))
                ui.note(
                    "Fix Tailscale and retry, choose a different endpoint or press Ctrl-C to pause."
                )
        elif choice == "2" and not persistent:
            ui.heading("Cloudflare Quick Tunnel")
            ui.warn(
                "Pausing setup or stopping the tunnel expires the address. Update both Linear URLs after a restart."
            )
            ui.note(
                "Cloudflare terminates HTTPS and can see OAuth callbacks and webhook content. Use test data."
            )
            ui.note("Terms at https://www.cloudflare.com/website-terms/")
            change = operations.plan(
                operations.inspect(services.target, model=False),
                operations.Action.TUNNEL,
            )
            require(
                ui.confirm(
                    "Install cloudflared privately and open this public tunnel?"
                ),
                "No tunnel opened.",
            )
            ui.busy("Starting Cloudflare Quick Tunnel…")
            redirect = operations.apply(change, approved=True, services=services)
            ui.ok("Cloudflare assigned a temporary address")
        else:
            ui.note(wizard.HINTS["endpoint"])
            while True:
                try:
                    redirect = settings.validate(
                        "endpoint", wizard.read_answer("endpoint")
                    )
                    require(
                        not persistent or not routing.temporary(redirect),
                        "Use a stable hostname for Always on.",
                    )
                    change = operations.plan(
                        operations.inspect(services.target, model=False),
                        routing.Proxy(redirect),
                    )
                    proxy = operations.apply(change, approved=True, services=services)
                    break
                except ValueError as exc:
                    ui.warn(str(exc))
            ui.value("Caddy template for your proxy", proxy)
            gh = change.before.github
            routes = "GET /oauth/callback and POST /webhooks/linear"
            if gh and gh.signing:
                routes += " plus POST /webhooks/github"
            ui.note(f"Route only {routes} to 127.0.0.1:8787.")
            ui.ask("Press Enter when DNS and HTTPS are ready")
    if previous and redirect != previous and not routing.temporary(previous):
        ui.warn("Update BOTH URLs in your Linear app after this step.")
    while True:
        try:
            from . import github_connection

            connection = github_connection.load(services.target) if active else None
            if not active and routing.socket_path(services.target, redirect):
                provider = "Cloudflare" if routing.temporary(redirect) else "Tailscale"
                ui.space()
                ui.note(
                    f"Waiting for the public {provider} address to reach this computer. "
                    f"Setup retries automatically for up to {routing.TUNNEL_WAIT} seconds."
                )
            ui.busy(
                "Checking the callback, signed webhook and blocked paths over HTTPS…"
            )
            with ui.countdown() as update:
                routing.verify(
                    services.target,
                    redirect,
                    active=active,
                    feedback=bool(connection and connection.signing),
                    progress=update,
                )
            ui.ok("Both Linear routes verified. Private paths are blocked.")
            return redirect
        except ValueError as exc:
            ui.warn(str(exc))
            if funnel.selected(services.target, redirect):
                ui.note("New Funnel DNS records can take up to 10 minutes to appear.")
            if not ui.confirm("Retry the check with the same public address?"):
                raise
