"""Minimal Catalyst SD-WAN Manager (vManage) REST client.

Certificate errors are ignored unless VMANAGE_VERIFY_SSL=true, because most
Managers run with self-signed certificates. With verification on,
VMANAGE_CA_CERT (if set) becomes the only trust anchor. Requests to the
Manager never go through an HTTP proxy.
"""

from __future__ import annotations

import http.cookiejar
import json
import ssl
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, HTTPSHandler, ProxyHandler, Request, build_opener


class VManageError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.body = body


def build_ssl_context(verify: bool, ca_cert: Path | None) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    if ca_cert is not None:
        context.load_verify_locations(cafile=str(ca_cert))
    else:
        context.load_default_certs()
    return context


class VManageClient:
    def __init__(self, base_url: str, username: str, password: str, verify_ssl: bool = False,
                 ca_cert: Path | None = None, timeout: int = 60) -> None:
        self.base_url = base_url.rstrip("/")
        self._username = username
        self._password = password
        self._timeout = timeout
        self._token = ""
        self._opener = build_opener(
            ProxyHandler({}),
            HTTPSHandler(context=build_ssl_context(verify_ssl, ca_cert)),
            HTTPCookieProcessor(http.cookiejar.CookieJar()),
        )

    def login(self) -> None:
        form = urlencode({"j_username": self._username, "j_password": self._password}).encode()
        request = Request(
            f"{self.base_url}/j_security_check",
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                body = response.read().decode(errors="replace")
        except (HTTPError, URLError, OSError) as exc:
            raise VManageError(f"login request failed: {exc}") from exc
        if "<html" in body.lower():
            raise VManageError("login failed (Manager returned the login page)")
        token = self._raw("GET", "/dataservice/client/token")
        self._token = token.strip()
        if not self._token or "<html" in self._token.lower():
            raise VManageError("could not obtain an XSRF token after login")

    def logout(self) -> None:
        try:
            self._raw("GET", "/logout?nocache=1")
        except VManageError:
            pass

    def _raw(self, method: str, path: str, body: object | None = None) -> str:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self._token:
            headers["X-XSRF-TOKEN"] = self._token
        request = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return response.read().decode(errors="replace")
        except HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            raise VManageError(f"{method} {path} -> HTTP {exc.code}", exc.code, detail) from exc
        except (URLError, OSError) as exc:
            raise VManageError(f"{method} {path} failed: {exc}") from exc

    def request(self, method: str, path: str, body: object | None = None) -> object:
        text = self._raw(method, path, body)
        if not text.strip():
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise VManageError(f"{method} {path} returned non-JSON content", body=text[:500]) from exc

    def get(self, path: str) -> object:
        return self.request("GET", path)

    def post(self, path: str, body: object) -> object:
        return self.request("POST", path, body)

    def put(self, path: str, body: object) -> object:
        return self.request("PUT", path, body)
