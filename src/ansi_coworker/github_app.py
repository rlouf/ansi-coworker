"""GitHub App authentication for one installation. Credentials stay on the host."""

import base64
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .install import private_file

API = "https://api.github.com"
APP_ID = "GITHUB_APP_ID"
INSTALL_ID = "GITHUB_APP_INSTALLATION_ID"
KEY = "GITHUB_APP_PRIVATE_KEY_PATH"
OWNER = "ANSI_GITHUB_FEEDBACK_USER"


class GitHubError(Exception):
    """Only operator-safe messages may cross the plugin boundary."""


def check(ok, message):
    if not ok:
        raise GitHubError(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def api(auth, path, body=None, *, method=None):
    request = Request(
        API + path,
        headers={
            **({"Authorization": "Bearer " + auth} if auth else {}),
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "ansi-coworker",
        },
        data=None if body is None else json.dumps(body).encode(),
        method=method,
    )
    try:
        with build_opener(NoRedirect).open(request, timeout=20) as response:
            return json.load(response)
    except (URLError, ValueError, OSError):
        raise GitHubError(
            "GitHub request failed. Check App credentials, repository access and permissions."
        ) from None


def encoded(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


@dataclass(frozen=True)
class App:
    id: str
    installation: str
    key: str

    def values(self):
        return {APP_ID: self.id, INSTALL_ID: self.installation, KEY: self.key}

    @classmethod
    def load(cls, env=os.environ):
        return cls(env[APP_ID], env[INSTALL_ID], env[KEY])

    def validate(self, workspace):
        check(
            all(
                re.fullmatch("[1-9][0-9]{0,18}", n)
                for n in (self.id, self.installation)
            ),
            "Enter numeric App and installation IDs.",
        )
        path = Path(self.key)
        check(
            path.is_absolute()
            and path.resolve() == path
            and path.is_file()
            and not path.is_relative_to(workspace.parent),
            "Use the absolute path of a private .pem file outside the guest workspace.",
        )
        private_file(path)

    def jwt(self):
        return app_jwt(self.id, self.key)

    def verify(self):
        info = api(self.jwt(), f"/app/installations/{self.installation}")
        check(
            str(info.get("app_id")) == self.id
            and str(info.get("id")) == self.installation
            and not info.get("suspended_at"),
            "Check the installation and App IDs.",
        )
        permissions = info["permissions"]
        check(
            permissions.get("contents") == permissions.get("pull_requests") == "write"
            and permissions.get("issues") in ("read", "write"),
            "Grant Contents and Pull requests read and write, and Issues read access.",
        )
        repositories = api(self.token(), "/installation/repositories?per_page=1")
        count = repositories.get("total_count")
        check(
            type(count) is int and count > 0 and repositories.get("repositories"),
            "Give the GitHub App access to at least one repository and retry.",
        )
        return info["account"], count

    def token(self, repo=None, *, write=False, review=False):
        permissions = {"contents": "read"} if repo else {"metadata": "read"}
        if review:
            permissions["pull_requests"] = "read"
        if write:
            check(repo, "A repository is required to publish.")
            permissions = {"contents": "write", "pull_requests": "write"}
        payload = {"permissions": permissions}
        if repo:
            payload["repositories"] = [repo.split("/")[1]]
        response = api(
            self.jwt(), f"/app/installations/{self.installation}/access_tokens", payload
        )
        token = response.get("token")
        check(
            isinstance(token, str) and token, "Could not obtain an installation token."
        )
        return token


def app_jwt(app_id, key):
    private_file(Path(key))
    now = int(time.time())
    payload = json.dumps({"iss": app_id, "iat": now - 60, "exp": now + 540})
    data = encoded(b'{"alg":"RS256","typ":"JWT"}') + b"." + encoded(payload.encode())
    try:
        signed = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key, "-passin", "pass:"],
            input=data,
            capture_output=True,
            timeout=10,
            check=True,
            env={"PATH": os.environ["PATH"]},
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise GitHubError("Check OpenSSL and the GitHub App's private key.") from None
    return (data + b"." + encoded(signed)).decode()
