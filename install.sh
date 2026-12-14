#!/bin/sh
# Read the whole function before doing anything when this file is piped to sh.
install_ansi_coworker() {
    set -eu
    umask 077
    if [ ! -t 1 ]; then
        echo "Run the installer in a private terminal. For SSH, use ssh -t." >&2
        exit 1
    fi
    # The pipe carries this script. Only the terminal should supply answers.
    exec </dev/tty
    if [ "$(id -u)" = 0 ]; then
        echo "Run setup as a regular user without sudo." >&2
        exit 1
    fi
    for tool in git python3; do
        command -v "$tool" >/dev/null || {
            echo "Install $tool and try again." >&2
            exit 1
        }
    done

    dir=${HOME:?Set HOME to your home directory}/ansi-coworker
    if [ -f "$HOME/ansi-linear/ansi-linear" ] || [ -f "$HOME/ansi-linear/ansi-coworker" ]; then
        echo "Found an existing checkout in ~/ansi-linear. See the upgrade instructions in docs/setup.md." >&2
        exit 1
    fi
    if ! mkdir "$dir"; then
        echo "A fresh directory is required. To resume your own checkout, run cd ~/ansi-coworker && ./ansi-coworker setup" >&2
        exit 1
    fi
    if ! git clone --branch main https://github.com/rlouf/ansi-coworker.git "$dir"; then
        rmdir "$dir" 2>/dev/null || true
        exit 1
    fi
    echo "Cloned into $dir. To resume, run cd ~/ansi-coworker && ./ansi-coworker setup"
    exec "$dir/ansi-coworker" setup
}

install_ansi_coworker
