"""The identity that may merge: a GitHub App of the owner, installed on bizdocs-V2 only.

Separate from the account that pushes fix branches. Its private key reaches only the Sentinel service, through
systemd credentials; Claude's Linux user cannot read it. Each use asks GitHub for a token that lives one hour, for
one repository, with three permissions. The key signs with openssl (no Python packages needed).
"""
from __future__ import annotations

import base64
import json
import subprocess
import time


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class AppToken:
    PERMISSIONS = {"contents": "write", "pull_requests": "write", "statuses": "write"}

    def __init__(self, app_id: str, key_path: str, call, slug: str, clock=time.time):
        """`call(method, url_path, body, bearer)` -> (status, json), relative to the API root."""
        self.app_id, self.key, self.call, self.slug, self.clock = app_id, key_path, call, slug, clock
        self._token, self._until = "", 0.0

    def _jwt(self) -> str:
        now = int(self.clock())
        text = _b64(b'{"alg":"RS256","typ":"JWT"}') + "." + _b64(json.dumps(
            {"iat": now - 60, "exp": now + 540, "iss": self.app_id}).encode())
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key], input=text.encode(),
                             capture_output=True, timeout=20, check=True).stdout
        return f"{text}.{_b64(sig)}"

    def __call__(self) -> str:
        if self.clock() < self._until:
            return self._token
        jwt = self._jwt()
        code, inst = self.call("GET", f"/repos/{self.slug}/installation", None, jwt)
        if code != 200:
            raise PermissionError(f"the deploy app is not installed on {self.slug} (HTTP {code})")
        code, tok = self.call("POST", f"/app/installations/{inst['id']}/access_tokens",
                              {"repositories": [self.slug.split("/")[1]], "permissions": self.PERMISSIONS}, jwt)
        if code != 201:
            raise PermissionError(f"GitHub refused the deploy app (HTTP {code})")
        self._token, self._until = tok["token"], self.clock() + 3000
        return self._token
