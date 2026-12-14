"""Own a macOS child through a private, per-launch Unix socket.

Darwin has no pidfd. Only the child's parent sends a signal, so a stale
process record can never stop a new process that reused the PID.
"""

import os
import re
import select
import signal
import socket
import subprocess
import sys
from pathlib import Path


def address(state, instance):
    if not re.fullmatch(r"[a-f0-9]{32}", instance):
        raise ValueError("Invalid service identity.")
    return str(state / (".ctl-" + instance))


def launch(state, instance, args, **options):
    path = address(state, instance)
    # Bind before returning so an immediate status or stop cannot race startup.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as control:
        control.bind(path)
        try:
            fd = control.fileno()
            return subprocess.Popen(
                [sys.executable, "-I", "-m", __name__, str(fd), *args],
                pass_fds=(fd,),
                **options,
            )
        except BaseException:
            os.unlink(path)
            raise


def connect(state, instance):
    path = address(state, instance)
    control = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        control.connect(path)
        return control
    except BaseException:
        control.close()
        raise


def supervise(control, args):
    # Block until the service exits, a stop arrives or the launcher rolls back.
    events, wake = socket.socketpair()
    with events, wake:
        wake.setblocking(False)
        for sig in (signal.SIGCHLD, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: None)
        signal.set_wakeup_fd(wake.fileno())
        try:
            with subprocess.Popen(args) as child:
                while child.poll() is None:
                    ready, _, _ = select.select([control, events], [], [])
                    if control in ready or events.recv(1)[0] != signal.SIGCHLD:
                        child.send_signal(signal.SIGINT)
                        break
        finally:
            signal.set_wakeup_fd(-1)


if __name__ == "__main__":
    with socket.socket(fileno=int(sys.argv[1])) as endpoint:
        try:
            supervise(endpoint, sys.argv[2:])
        finally:
            Path(endpoint.getsockname()).unlink(missing_ok=True)
