"""Prepare a private Linux v0.10.0 boot bundle with one virtio port open."""

import gzip
import hashlib
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

RELEASE = "https://github.com/rlouf/ansi/releases/download/v0.10.0"
DIGESTS = {
    "x86_64": "e519b3746c3b1979e923bd5c92583036faec0f9c854b5f27704f31776a99a8ed",
    "aarch64": "07a4ced5d7adbb1117901168824b1ba6374a9aa5b4e1013f6936fe166ae5d01d",
}


def single_open(initrd):
    # The Linux virtio console only permits one opener. Share the
    # read/write descriptor between the guest's stdin and stdout.
    old = b"--guest-stdio < /dev/virtio-ports/ansi-executor > /dev/virtio-ports/ansi-executor"
    new = b"--guest-stdio 0<> /dev/virtio-ports/ansi-executor 1>&0"
    cpio = gzip.decompress(initrd)
    if not cpio.startswith(b"070701") or cpio.count(old) != 1:
        raise ValueError("Unexpected ansi v0.10.0 initramfs")
    # Keep the newc file length, offsets, modes and ownership intact.
    return gzip.compress(cpio.replace(old, new.ljust(len(old))), mtime=0)


def prepare(directory):
    arch = os.uname().machine
    digest = DIGESTS[arch]
    url = f"{RELEASE}/ansi-microvm-{arch}.tar.gz"
    data = subprocess.check_output(["curl", "-fsSL", "--retry", "3", url])
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Unexpected ansi v0.10.0 boot bundle checksum")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        kernel = archive.extractfile("vmlinuz").read()
        initrd = single_open(archive.extractfile("initramfs.cpio.gz").read())
    directory.mkdir(mode=0o700)
    (directory / "vmlinuz").write_bytes(kernel)
    (directory / "initramfs.cpio.gz").write_bytes(initrd)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
