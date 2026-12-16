#!/bin/sh
# Read the entire function before taking terminal input under curl | sh.
install_ansi_coworker() {
    set -eu
    umask 077
    version=0.2.2
    setup=yes
    case "$*" in
        "") ;;
        --no-setup) setup=no ;;
        *) echo "Usage: install.sh [--no-setup]" >&2; exit 2 ;;
    esac
    if [ "$setup" = yes ]; then
        if [ ! -t 1 ]; then
            echo "Run the installer in a private terminal. For SSH, use ssh -t." >&2
            exit 1
        fi
        exec </dev/tty
    fi
    if [ "$(id -u)" = 0 ]; then
        echo "Run setup as a regular user without sudo." >&2
        exit 1
    fi
    case "$(uname -sm)" in
        "Linux x86_64"|"Linux aarch64")
            target=$(uname -m)-unknown-linux-gnu
            if [ "$setup" = yes ] && [ ! -c /dev/kvm ] &&
                [ ! -f "$HOME/.local/state/ansi-coworker/receiver.env" ] &&
                [ ! -f "$HOME/.local/state/ansi-linear/receiver.env" ]; then
                echo "Missing /dev/kvm. Enable hardware or nested virtualization before setup." >&2
                exit 1
            fi ;;
        "Darwin arm64") target=aarch64-apple-darwin ;;
        *) echo "Use Apple Silicon macOS or x86-64 or ARM64 Ubuntu with KVM." >&2; exit 1 ;;
    esac
    prefix=$HOME/.local/opt/ansi-coworker/releases
    bin=$HOME/.local/bin
    command=$bin/ansi-coworker
    for tool in curl tar; do
        command -v "$tool" >/dev/null || { echo "Install $tool first." >&2; exit 1; }
    done
    if [ -e "$command" ] || [ -L "$command" ]; then
        case "$(readlink "$command" || true)" in
            "$prefix"/*/bin/ansi-coworker) ;;
            *) echo "Keeping $command. Move it or upgrade with its original package manager." >&2; exit 1 ;;
        esac
    fi
    mkdir -p "$prefix" "$bin"
    tmp=$(mktemp -d "$prefix/.install.XXXXXXXX")
    trap 'rm -rf "$tmp"' EXIT
    trap 'exit 1' HUP INT TERM
    name=ansi-coworker-$version-$target
    url=https://github.com/rlouf/ansi-coworker/releases/download/v$version/$name.tar.gz
    echo "Downloading ansi-coworker $version for $target…"
    curl -fsSL --retry 3 "$url.sha256" -o "$tmp/checksum"
    curl -fsSL --retry 3 "$url" -o "$tmp/archive"
    if command -v sha256sum >/dev/null; then
        hash=$(sha256sum < "$tmp/archive")
    else
        hash=$(shasum -a 256 < "$tmp/archive")
    fi
    hash=$(printf '%s' "$hash" | cut -d ' ' -f 1)
    if [ "$(cat "$tmp/checksum")" != "$hash  $name.tar.gz" ]; then
        echo "Checksum mismatch. No changes to the installed command." >&2
        exit 1
    fi
    dest=$prefix/$version-$hash
    if [ ! -d "$dest" ]; then
        tar -xzf "$tmp/archive" -C "$tmp"
        test "$("$tmp/$name/bin/ansi-coworker" --version)" = "ansi-coworker $version"
        mv "$tmp/$name" "$dest"
    fi
    test "$("$dest/bin/ansi-coworker" --version)" = "ansi-coworker $version"
    ln -s "$dest/bin/ansi-coworker" "$tmp/command"
    mv -f "$tmp/command" "$command"
    rm -rf "$tmp"
    trap - EXIT HUP INT TERM
    echo "Installed $command. Existing checkouts and settings are unchanged."
    if [ "$(command -v ansi-coworker || true)" != "$command" ]; then
        echo 'To use this version, add the following line to your shell profile.'
        echo "export PATH=\"\$HOME/.local/bin:\$PATH\""
    fi
    if [ "$setup" = yes ]; then
        exec "$command"
    fi
}

install_ansi_coworker "$@"
