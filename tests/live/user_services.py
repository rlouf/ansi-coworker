"""Exercise the unpacked release with the real user manager on a disposable runner."""

import os
import secrets
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

from ansi_coworker import host, managed, settings, systemd
from ansi_coworker.bridge import health
from ansi_coworker.install import Installation


def main():
    if os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted":
        sys.exit("Requires a disposable GitHub-hosted runner.")
    target = Installation(progress=print)
    assert not target.state.exists() and not systemd.template(target).exists()
    target.paths()
    link = target.home / ".local/bin/ansi-coworker"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(Path(sys.prefix).parent / "bin/ansi-coworker")
    values = {
        "LINEAR_REDIRECT_URI": "https://coworker.example.org/oauth/callback",
        "LINEAR_CLIENT_ID": "fixture",
        "LINEAR_TEAM_ID": str(uuid4()),
        "LINEAR_ACTOR_IDS": str(uuid4()),
        "LINEAR_CLIENT_SECRET": secrets.token_hex(),
        "LINEAR_WEBHOOK_SECRET": secrets.token_hex(),
    }
    unit = systemd.unit("receiver")

    def pid():
        return int(systemd.ctl("show", "-p", "MainPID", "--value", unit))

    try:
        with settings.locked(target):
            settings.save(target.receiver, settings.render("", values))
            services = managed.Services(target)
            with systemd.install(target, values["LINEAR_REDIRECT_URI"]):
                assert (
                    "%h/.local/bin/ansi-coworker"
                    in systemd.template(target).read_text()
                )
                services.receiver()
                assert services.settings_current()
            for role in systemd.ROLES:
                assert systemd.ctl("is-enabled", systemd.unit(role)) == b"enabled"
            before = pid()
            assert before
            systemd.ctl("kill", "-s", "SIGKILL", unit)
            host.until(
                lambda: (
                    pid() not in (0, before) and health.running(target.state, "writer")
                ),
                40,
                "Receiver did not recover after process loss.",
            )
            services.receiver()
        subprocess.run([link, "stop"], check=True)
        assert not pid() and not health.running(target.state, "writer")
        services.receiver()
        assert pid()
    finally:
        systemd.remove(target)
        link.unlink()
    assert not systemd.installed(target) and not health.running(target.state, "writer")


if __name__ == "__main__":
    main()
