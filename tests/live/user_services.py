"""Exercise the unpacked release with the real user manager on a disposable runner."""

import os
import secrets
import shutil
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from ansi_coworker import host, managed, settings, systemd
from ansi_coworker.bridge import health, state
from ansi_coworker.install import Installation


def prepare_runtime(target, values):
    """Provide an idle, authorized listener with no public provider credentials."""
    systemd.check_kvm()
    assert not target.profile.exists()
    target.profile.parent.mkdir(mode=0o700, exist_ok=True)
    settings.save(
        target.profile,
        '[[models]]\nname="scripted"\nmodel="scripted"\ndefault=true\n'
        'url="http://127.0.0.1:9/v1/chat/completions"\n',
    )
    target.data.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copytree(Path(os.environ["RUNNER_TEMP"]) / "check-boot", target.boot)
    target.prepare(update_listener=False)
    with closing(state.connect(target.state)) as db:
        db.execute(
            "INSERT INTO installation VALUES(1,?,'org',?,'app',?,?,4102444800)",
            (
                values["LINEAR_CLIENT_ID"],
                values["LINEAR_TEAM_ID"],
                secrets.token_hex(),
                secrets.token_hex(),
            ),
        )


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
    guest = Path("/dev/kvm").is_char_device()

    def pid():
        return int(systemd.ctl("show", "-p", "MainPID", "--value", unit))

    try:
        with settings.locked(target):
            settings.save(target.receiver, settings.render("", values))
            if guest:
                prepare_runtime(target, values)
            services = managed.Services(target)
            with systemd.install(target, values["LINEAR_REDIRECT_URI"]):
                assert (
                    "%h/.local/bin/ansi-coworker"
                    in systemd.template(target).read_text()
                )
                services.receiver()
                assert services.settings_current()
                if guest:
                    services.runtime()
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
            if guest:
                assert health.running(target.state, "listener")
        subprocess.run([link, "stop"], check=True)
        assert not pid() and not health.running(target.state, "writer")
        if guest:
            assert not health.running(target.state, "listener")
            subprocess.run([link, "start"], check=True, timeout=180)
            assert health.running(target.state, "listener")
        else:
            services.receiver()
        assert pid()
    finally:
        systemd.remove(target)
        link.unlink()
    assert not systemd.installed(target) and not health.running(target.state, "writer")
    assert not health.running(target.state, "listener")


if __name__ == "__main__":
    main()
