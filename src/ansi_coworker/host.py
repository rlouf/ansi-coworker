"""Host checks shared by setup and the systemd preflight."""

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

from .bootstrap import ANSI_VERSION


def require(ok, message):
    if not ok:
        raise ValueError(message)


def private_file(path, *, confirm_permissions=None):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    require(
        not stat.S_ISLNK(info.st_mode),
        f"{path} is a symbolic link. Use a private regular file with mode 0600.",
    )
    require(stat.S_ISREG(info.st_mode), f"{path} must be a regular file.")
    require(
        info.st_uid == os.getuid(),
        f"{path} belongs to another user. Use a file owned by your account.",
    )
    require(
        info.st_nlink == 1,
        f"{path} has multiple hard links. Use a separate private file.",
    )
    mode = stat.S_IMODE(info.st_mode)
    if mode == 0o600:
        return
    message = f"{path} has mode {mode:04o}."
    if confirm_permissions is None or mode & 0o600 != 0o600:
        raise ValueError(f"{message} Use 0600 (owner read/write only).")

    # Pin the original file while the user decides. Never chmod a replacement
    # or a file that acquired another link during the prompt.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        require(
            confirm_permissions(
                f"{message} Restrict it to 0600 (owner read/write only)?"
            ),
            "Permissions unchanged. Check ~/.ansi/models.toml and repeat setup.",
        )
        current = os.fstat(fd)
        require(
            os.path.samestat(info, current)
            and os.path.samestat(current, path.lstat())
            and current.st_uid == os.getuid()
            and current.st_nlink == 1
            and current.st_ctime_ns == info.st_ctime_ns,
            "The model profile changed. Check ~/.ansi/models.toml and repeat setup.",
        )
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def until(test, seconds, message):
    deadline = time.monotonic() + seconds
    while True:
        result = test()
        if result:
            return result
        require(time.monotonic() < deadline, message)
        time.sleep(0.25)


def command(*args, error, raw=False, allow_failure=False, explain=None, **options):
    try:
        process = subprocess.run(
            args,
            check=False,
            capture_output=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
            **options,
        )
        if process.returncode and not allow_failure:
            if explain:
                error = explain(json.loads(process.stdout)) + error
            raise ValueError(error)
        return process.stdout.strip() if raw else json.loads(process.stdout)
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, UnicodeError):
        raise ValueError(error) from None


def storage(path):
    info = path.stat()
    require(
        path.is_dir()
        and path.resolve() == path
        and info.st_uid == os.getuid()
        and info.st_mode & 0o777 == 0o700
        and os.access(path, os.W_OK | os.X_OK),
        f"expected a private, writable 0700 directory at {path}",
    )
    space(path)


def space(path):
    require(shutil.disk_usage(path).free >= 1 << 30, f"Free at least 1 GiB at {path}.")


def identity(root):
    store = root / "bridge.sqlite"
    if store.is_file():
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT client,team,org,app FROM installation").fetchone()
    return None


def check_binding(row, config, env):
    if not row:
        return False
    require(row[:2] == (config.client, config.team), "Linear app or team mismatch")
    for key, actual in zip(("LINEAR_ORGANIZATION_ID", "LINEAR_APP_USER_ID"), row[2:]):
        require(env.get(key, actual) == actual, f"{key} mismatch")
    return True


def binding(root, config, env):
    return check_binding(identity(root), config, env)


def vfkit():
    if "ANSI_VFKIT" in os.environ:
        path = os.environ["ANSI_VFKIT"]
        require(os.path.isfile(path) and os.access(path, os.X_OK), "Check ANSI_VFKIT.")
        return os.path.realpath(path)
    return shutil.which("vfkit") or shutil.which("/opt/homebrew/bin/vfkit")


QEMU_PACKAGES = {
    "x86_64": ("qemu-system-x86",),
    # Ubuntu only recommends the option ROM used by the image builder's NIC.
    "aarch64": ("qemu-system-arm", "ipxe-qemu"),
}


def has_network_rom(machine, qemu):
    if machine != "aarch64":
        return True
    # Ask the selected QEMU where it looks, without booting a VM or using the network.
    paths = command(
        qemu,
        "-L",
        "help",
        raw=True,
        env={},
        error="Cannot inspect the QEMU firmware directories. Check qemu-system-aarch64 -L help.",
    )
    for path in paths.splitlines():
        rom = Path(os.fsdecode(path)) / "efi-virtio.rom"
        if rom.is_absolute() and rom.is_file() and os.access(rom, os.R_OK):
            return True
    return False


def virtualization():
    import fcntl

    if sys.platform == "darwin":
        import platform

        require(
            os.uname().machine in ("arm64", "aarch64")
            and int(platform.mac_ver()[0].split(".")[0] or 0) >= 13,
            "Use macOS 13 or later on Apple Silicon.",
        )
        require(vfkit(), "Install vfkit with 'brew install vfkit'.")
        message = (
            "Hardware virtualization is unavailable. Run setup directly on your Mac."
        )
        require(
            command(
                "/usr/sbin/sysctl", "-n", "kern.hv_support", raw=True, error=message
            )
            == b"1",
            message,
        )
        return
    machine = os.uname().machine
    require(
        sys.platform == "linux" and machine in QEMU_PACKAGES,
        "requires x86-64 or ARM64 Linux",
    )
    require(
        os.path.exists("/dev/kvm"),
        "Missing /dev/kvm. Enable hardware or nested virtualization.",
    )
    qemu = shutil.which(f"qemu-system-{machine}")
    require(qemu, f"Install {' '.join(QEMU_PACKAGES[machine])} for the microVM.")
    require(
        has_network_rom(machine, qemu),
        "QEMU cannot find efi-virtio.rom for first boot. On Ubuntu run sudo apt-get install ipxe-qemu.",
    )
    try:
        with open("/dev/kvm", "rb+", buffering=0) as device:
            require(fcntl.ioctl(device, 0xAE00) == 12, "unsupported KVM API version")
    except OSError:
        raise ValueError(
            "cannot use /dev/kvm. Check virtualization and the kvm group."
        ) from None


def model(probe, run):
    profiles = run(
        "ansi", "models", "--json", error="cannot read ansi model configuration"
    )
    defaults = [m for m in profiles if m["default"]]
    require(len(defaults) == 1, "configure one default model in ~/.ansi/models.toml")
    default = defaults[0]
    require(
        default["auth"]["ready"], "default model credentials unavailable to runtime"
    )
    if probe:
        check = run(
            "ansi",
            "models",
            "doctor",
            "--json",
            default["name"],
            error="default model probe failed or timed out",
        )
        require(
            check["ok"], "default model probe failed. Check URL, credentials and quota."
        )
    return default.get("name")


def version(run):
    error = (
        f"Reinstall ansi-coworker or install the paired ansi v{ANSI_VERSION} release."
    )
    require(
        run("ansi", "--version", raw=True, error=error)
        == f"ansi {ANSI_VERSION}".encode(),
        error,
    )
