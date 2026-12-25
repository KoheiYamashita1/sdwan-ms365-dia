"""Minimal Catalyst SD-WAN Manager (vManage) REST client.

VManageClient logs in to a dedicated Manager with a user name and password.
Certificate errors are ignored unless VMANAGE_VERIFY_SSL=true, because most
Managers run with self-signed certificates. With verification on,
VMANAGE_CA_CERT (if set) becomes the only trust anchor. Requests to the
Manager never go through an HTTP proxy.

CloudVManageClient reaches a cloud-delivered (shared) Manager with an API token
through Cisco's API gateway. Certificates are always verified there, and the
proxy environment variables are honored because the gateway is on the internet.
"""

from __future__ import annotations

import fcntl
import http.cookiejar
import json
import logging
import re
import ssl
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

log = logging.getLogger("ms365_dia")

CLOUD_SSP_URL = "https://ssp.sdwan.cisco.com"
CLOUD_GATEWAY_INFO = "/ssp/api/v6/apigw/info/"
CLOUD_MIN_INTERVAL = 0.25  # the cloud Manager allows 5 calls per second
CLOUD_RETRY_WAITS = (2.0, 5.0, 10.0)
CLOUD_LOGIN_INTERVAL = 5.0
CLOUD_LOGIN_RETRY_WAITS = (5.0, 10.0, 20.0)
BAD_REQUEST = 400
UNAUTHORIZED = 401
AUTH_REFUSED = (UNAUTHORIZED, 403, 302, 303, 307)
RATE_LIMITED = 429
GATEWAY_ERRORS = (502, 503, 504)
_GATEWAY_HOST_RE = re.compile(r"^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+(:\d{1,5})?\Z")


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

    def _auth_headers(self) -> dict[str, str]:
        return {"X-XSRF-TOKEN": self._token} if self._token else {}

    def _raw(self, method: str, path: str, body: object | None = None) -> str:
        headers = {"Accept": "application/json", **self._auth_headers()}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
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


class _NoRedirect(HTTPRedirectHandler):
    """urllib would send the Authorization header on to whatever host a redirect names."""

    def redirect_request(self, *_args: object) -> None:
        return None


class CloudVManageClient(VManageClient):
    """The same calls, authenticated with an API token (JWT) through the cloud API gateway.

    Logins in quick succession can fail, so they are kept CLOUD_LOGIN_INTERVAL apart
    (`login_stamp` shares the time of the last one between processes) and tried again
    after a pause. A call whose authentication is refused logs in again once.
    """

    def __init__(self, api_token: str, org: str, timeout: int = 60, login_stamp: Path | None = None,
                 sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic) -> None:
        self.base_url = CLOUD_SSP_URL
        self._api_token = api_token
        self._org = org
        self._timeout = timeout
        self._login_stamp = login_stamp
        self._token = ""
        self._bearer = ""
        self._sleep = sleep
        self._clock = clock
        self._next_call = 0.0
        self._opener = build_opener(HTTPSHandler(context=build_ssl_context(True, None)), _NoRedirect())

    def login(self) -> None:
        with self._login_turn():
            for wait in (*CLOUD_LOGIN_RETRY_WAITS, None):
                try:
                    return self._login_once()
                except VManageError as exc:
                    if exc.status == BAD_REQUEST:
                        raise VManageError(f"Cisco refused the API token or its organization: {exc.body[:300]}",
                                           exc.status, exc.body) from exc
                    if wait is None:
                        raise
                    log.warning("cloud login failed (%s); logging in again in %.0f s", exc, wait)
                    self._sleep(wait)

    @contextmanager
    def _login_turn(self) -> Iterator[None]:
        """One login at a time, and not right after the previous one, across processes."""
        if self._login_stamp is None:
            yield
            return
        self._login_stamp.parent.mkdir(parents=True, exist_ok=True)
        with self._login_stamp.open("a+", encoding="ascii") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.seek(0)
            try:
                elapsed = time.time() - float(handle.read())
            except ValueError:
                elapsed = CLOUD_LOGIN_INTERVAL
            if 0 <= elapsed < CLOUD_LOGIN_INTERVAL:
                log.info("waiting %.1f s before the next cloud login", CLOUD_LOGIN_INTERVAL - elapsed)
                self._sleep(CLOUD_LOGIN_INTERVAL - elapsed)
            try:
                yield
            finally:
                handle.truncate(0)
                handle.write(str(time.time()))

    def _login_once(self) -> None:
        """Ask Cisco which gateway serves the organization, then get the XSRF token from it."""
        self.base_url, self._bearer, self._token = CLOUD_SSP_URL, "", ""
        answer = self._send("POST", CLOUD_GATEWAY_INFO,
                            {"org": self._org, "apikey": self._api_token, "is_redirect": False})
        try:
            gateway = json.loads(answer).get("gateway_url")
        except (json.JSONDecodeError, AttributeError):
            gateway = None
        if not isinstance(gateway, str) or not _GATEWAY_HOST_RE.match(gateway):
            raise VManageError("Cisco returned no usable API gateway for this organization")
        self.base_url, self._bearer = f"https://{gateway}", self._api_token
        self._token = self._send("GET", "/dataservice/client/token").strip()
        if not self._token:
            raise VManageError("the API gateway returned no XSRF token")

    def logout(self) -> None:
        """Nothing to close: the token is not a login session, and must stay valid for the next run."""

    def _auth_headers(self) -> dict[str, str]:
        headers = super()._auth_headers()
        if self._bearer:
            headers["Authorization"] = f"Bearer {self._bearer}"
        return headers

    def _send(self, method: str, path: str, body: object | None = None) -> str:
        """One call, kept under the rate limit; a login page counts as refused authentication."""
        delay = self._next_call - self._clock()
        if delay > 0:
            self._sleep(delay)
        self._next_call = self._clock() + CLOUD_MIN_INTERVAL
        try:
            text = super()._raw(method, path, body)
        except VManageError as exc:
            exc.body = exc.body.replace(self._api_token, "<API token>")
            raise
        if "<html" in text[:1000].lower():
            raise VManageError(f"{method} {path} returned a login page", UNAUTHORIZED, text[:500])
        return text

    def _raw(self, method: str, path: str, body: object | None = None) -> str:
        """Send a call, repeating it only when that cannot carry out a write twice.

        A call refused for its authentication or the rate limit was not carried out, so
        any method is sent again. After a gateway error a write may have gone through,
        so only reads are.
        """
        waits = iter(CLOUD_RETRY_WAITS)
        logged_in_again = False
        while True:
            try:
                return self._send(method, path, body)
            except VManageError as exc:
                if exc.status in AUTH_REFUSED and not logged_in_again:
                    log.warning("%s; logging in again", exc)
                    logged_in_again = True
                    self.login()
                    continue
                retry = exc.status == RATE_LIMITED or (method == "GET" and exc.status in GATEWAY_ERRORS)
                wait = next(waits, None) if retry else None
                if wait is None:
                    raise
                log.warning("%s; trying again in %.0f s", exc, wait)
                self._sleep(wait)
