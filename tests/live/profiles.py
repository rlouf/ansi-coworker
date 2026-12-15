"""Credential-free test profiles. Run via Make from a synced checkout."""

import argparse
import ipaddress
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(HERE), str(ROOT / "src")]

RESTART = "test_restart_releases_worker_and_later_followup_still_routes"
RUNTIME = [
    "test_runtime.RuntimeTest",
    "test_repositories.GitMounted",
    "test_github.GitHubTest",
    "test_linear_reads.LinearReadTest",
    "test_github_feedback.FeedbackRuntimeTest",
    "test_clarification.Clarifications",
    "test_workflow.WorkflowTests",
    "test_work_log.Milestones",
    "test_stop.RuntimeStop",
    "test_failures.RuntimeFailures",
    "test_delivery.RuntimeDelivery",
]


def loopback_only(event, args):
    # Reject unexpected DNS lookups too. Local datagrams and 9P use AF_UNIX.
    if event == "socket.getaddrinfo":
        host = args[0]
    elif event in ("socket.connect", "socket.sendto"):
        sock, address = args
        if sock.family == socket.AF_UNIX:
            return
        host = address[0]
    else:
        return
    if host in (None, "localhost"):
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise AssertionError("Unexpected network access in a local test")


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item


def offline():
    from test_patch import Sandbox
    from test_runtime import RuntimeExample

    suite = unittest.TestSuite()
    for path in (ROOT / "tests", ROOT / "examples/packing-list", HERE):
        discovered = unittest.TestLoader().discover(str(path))
        for test in cases(discovered):
            if isinstance(test, (RuntimeExample, Sandbox)):
                continue
            suite.addTest(test)
    return suite


def vm_ready():
    import fcntl

    qemu = "qemu-system-" + os.uname().machine
    if sys.platform != "linux" or os.getuid() == 0 or not shutil.which(qemu):
        return False
    try:
        with open("/dev/kvm", "rb+", buffering=0) as device:
            return fcntl.ioctl(device, 0xAE00) == 12  # KVM_GET_API_VERSION
    except OSError:
        return False


def run(profile):
    from evidence import measurements, milliseconds, utc

    target = ROOT / ".state/test-results" / f"{profile}.json"
    target.unlink(missing_ok=True)
    if profile == "vm" and not vm_ready():
        sys.exit("Requires Linux, a regular user, QEMU and working /dev/kvm.")
    if profile != "vm":
        sys.addaudithook(loopback_only)

    if profile == "offline":
        suite = offline()
    else:
        names = {
            "walkthrough": ["walkthrough.PackingList"],
            "runtime": RUNTIME,
            "vm": [
                f"vm.Guest.{RESTART}",
                "vm.GitGuest.test_real_guest_checkout_and_draft",
            ],
            "drafts": ["test_drafts.Drafts"],
        }
        suite = unittest.defaultTestLoader.loadTestsFromNames(names[profile])

    start = time.monotonic()
    report = {"profile": profile, "started_utc": utc()}
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful() or not result.testsRun or result.skipped:
        sys.exit("Profile incomplete. Resolve failures or missing prerequisites.")
    report.update(
        tests=result.testsRun,
        elapsed_ms=milliseconds(time.monotonic() - start),
        **measurements,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "profile",
        choices=["offline", "walkthrough", "runtime", "vm", "drafts", "vm-capable"],
    )
    profile = parser.parse_args().profile
    if profile == "vm-capable":
        sys.exit(0 if vm_ready() else 1)
    with tempfile.TemporaryDirectory() as home:
        path = os.environ["PATH"]
        os.environ.clear()
        os.environ.update(HOME=home, PATH=path, GIT_CONFIG_NOSYSTEM="1")
        run(profile)


if __name__ == "__main__":
    main()
