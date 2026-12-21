from __future__ import annotations

from copy import copy
import json
import http.cookiejar
from http.client import IncompleteRead
from pathlib import Path
import random
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, HTTPSHandler, Request, build_opener, urlopen
from urllib.parse import urlsplit

from .models import FetchResult


DEFAULT_HEADERS = {
    "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.8",
    "Cache-Control": "no-cache",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}
# Seconds between reads and minimum delay after an HTTP 429, respectively.
BOARD_LIMITS = {
    "visa.wd5.myworkdayjobs.com": (8, 30),
    "nvidia.wd5.myworkdayjobs.com": (3, 10),
    "jobs.nvidia.com": (3, 15),
}
BLOCK_MARKERS = (
    "access denied",
    "attention required! | cloudflare",
    "please enable javascript and cookies to continue",
    "request unsuccessful. incapsula incident id",
    "<title>just a moment",
)


class FetchError(RuntimeError):
    pass


class ScanBudgetExceeded(FetchError):
    """Stop this lookup, keeping the source incomplete for the next scan."""


def trusted_ssl_context() -> ssl.SSLContext:
    """Build a verified TLS context, including framework Pythons without a CA path."""
    defaults = ssl.get_default_verify_paths()
    candidates = (
        defaults.cafile,
        defaults.openssl_cafile,
        "/etc/ssl/cert.pem",
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
    )
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return ssl.create_default_context(cafile=candidate)
    return ssl.create_default_context()


class HttpClient:
    def __init__(self, timeout_seconds: int, attempts: int = 2) -> None:
        self.timeout_seconds = timeout_seconds
        self.attempts = attempts
        self.deadline: float | None = None
        self.ssl_context = trusted_ssl_context()
        self._board_pacing = {
            host: (threading.Lock(), 0.0)
            for host in (*BOARD_LIMITS, "linkedin.com")
        }

    def for_community_details(self) -> HttpClient:
        """Short requests for the supplementary feeds, sharing the same site pacing."""
        client = copy(self)
        client.timeout_seconds = min(8, self.timeout_seconds)
        client.attempts = 1
        return client

    def _timeout(self, limit: int | None = None) -> float:
        timeout = min(self.timeout_seconds, limit or self.timeout_seconds)
        if self.deadline is None:
            return timeout
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise ScanBudgetExceeded("scan budget exhausted, will retry next scan")
        return min(timeout, remaining)

    def _wait(self, delay: float) -> None:
        if self.deadline is not None and time.monotonic() + delay >= self.deadline:
            raise ScanBudgetExceeded("not enough scan time for backoff, will retry next scan")
        time.sleep(delay)

    def fetch(
        self,
        url: str,
        extra_headers: dict[str, str] | None = None,
        method: str = "GET",
        body: str = "",
    ) -> FetchResult:
        headers = dict(DEFAULT_HEADERS)
        headers.update(extra_headers or {})
        encoded_body = body.encode("utf-8") if body else None
        last_error: Exception | None = None
        for attempt in range(self.attempts):
            self._timeout()
            try:
                self._pace_linkedin(url)
                self._pace_board(url)
                request = Request(url, data=encoded_body, headers=headers, method=method)
                with self._open_request(request) as response:
                    response_body = response.read()
                    content_type = response.headers.get("Content-Type", "")
                    charset = response.headers.get_content_charset() or "utf-8"
                    text = response_body.decode(charset, errors="replace")
                    self._check_for_block_page(text, content_type)
                    return FetchResult(
                        requested_url=url,
                        final_url=response.geturl(),
                        content_type=content_type,
                        text=text,
                    )
            except ScanBudgetExceeded:
                raise
            except HTTPError as error:
                last_error = error
                if error.code not in {408, 425, 429, 500, 502, 503, 504}:
                    break
                retry_after = error.headers.get("Retry-After", "")
                delay = int(retry_after) if retry_after.isdigit() else 1.5 * (attempt + 1)
                host = urlsplit(url).hostname
                if error.code == 429 and host in BOARD_LIMITS:
                    # A throttled detail also affects the next directory page.
                    # Share the cooldown with other users of this board.
                    cooldown = BOARD_LIMITS[host][1]
                    delay = max(delay, cooldown)
                    lock, _ = self._board_pacing[host]
                    with lock:
                        until = max(self._board_pacing[host][1], time.monotonic() + delay)
                        self._board_pacing[host] = (lock, until)
                    if delay > cooldown:
                        break
                    continue  # The shared host timer handles the wait on retry.
                if attempt + 1 == self.attempts or delay > 10:
                    break  # Defer to the next scheduled check instead of retrying early.
                self._wait(delay + random.random() / 4)
            except (
                TimeoutError,
                URLError,
                OSError,
                FetchError,
                IncompleteRead,
                json.JSONDecodeError,
            ) as error:
                last_error = error
                if (
                    "CERTIFICATE_VERIFY_FAILED" in str(error) or isinstance(error, IncompleteRead)
                ) and shutil.which("curl"):
                    try:
                        return self._fetch_with_curl(url, headers, method, body)
                    except FetchError as curl_error:
                        last_error = curl_error
                if attempt + 1 < self.attempts:
                    self._wait(1.5 * (attempt + 1) + random.random() / 4)
        detail = str(last_error) if last_error else "unknown fetch error"
        raise FetchError(f"{url}: {detail}") from last_error

    def _pace_board(self, url: str) -> None:
        """Space out search, detail and retry requests to each rate-limited board."""
        host = urlsplit(url).hostname
        if host in BOARD_LIMITS:
            self._pace(host, BOARD_LIMITS[host][0])

    def _pace(self, host: str, interval: float) -> None:
        lock, _ = self._board_pacing[host]
        with lock:
            self._timeout()
            delay = self._board_pacing[host][1] - time.monotonic()
            if delay > 30:
                raise FetchError(f"{host}: long Retry-After, deferring to a later scan")
            if delay > 0:
                self._wait(delay)
            self._board_pacing[host] = (lock, time.monotonic() + interval)

    def _pace_linkedin(self, url: str) -> None:
        """Share one request budget across employer feeds and retries."""
        host = urlsplit(url).hostname or ""
        if host != "linkedin.com" and not host.endswith(".linkedin.com"):
            return
        self._pace("linkedin.com", 3.0)

    def _open_request(self, request: Request):
        """Dayforce's anonymous search needs its normal CSRF token and session cookie."""
        parts = urlsplit(request.full_url)
        if (
            parts.hostname == "jobs.dayforcehcm.com"
            and parts.path.startswith("/api/geo/")
            and request.get_method() == "POST"
        ):
            opener = build_opener(
                HTTPSHandler(context=self.ssl_context),
                HTTPCookieProcessor(http.cookiejar.CookieJar()),
            )
            with opener.open(
                Request("https://jobs.dayforcehcm.com/api/auth/csrf", headers=DEFAULT_HEADERS),
                timeout=self._timeout(),
            ) as response:
                token = json.load(response).get("csrfToken")
            if not isinstance(token, str) or not token:
                raise FetchError("Dayforce did not provide an anonymous search token")
            request.add_header("X-CSRF-TOKEN", token)
            return opener.open(request, timeout=self._timeout())
        return urlopen(request, timeout=self._timeout(), context=self.ssl_context)

    def url_exists(self, url: str, *, timeout: int | None = None) -> bool:
        """Reject confirmed dead links while treating transient verification failures as live."""
        request = Request(url, headers=DEFAULT_HEADERS, method="HEAD")
        try:
            with urlopen(request, timeout=self._timeout(timeout),
                         context=self.ssl_context) as response:
                return response.status < 400
        except HTTPError as error:
            return error.code not in {404, 410}
        except (TimeoutError, URLError, OSError):
            return True

    def _fetch_with_curl(
        self,
        url: str,
        headers: dict[str, str],
        method: str,
        body: str,
    ) -> FetchResult:
        """Use curl's native trust store when a framework Python lacks an intermediate CA."""
        marker = "\n__APM_NOTIFIER_CURL_METADATA__"
        timeout = self._timeout()
        command = [
            shutil.which("curl") or "curl",
            "--fail",
            "--location",
            "--compressed",
            "--silent",
            "--show-error",
            "--max-time",
            str(timeout),
        ]
        for key, value in headers.items():
            command.extend(("--header", f"{key}: {value}"))
        if method != "GET":
            command.extend(("--request", method))
        if body:
            command.extend(("--data-binary", body))
        command.extend(("--write-out", f"{marker}%{{url_effective}}\t%{{content_type}}", url))
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout + 5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise FetchError(f"{url}: curl fallback failed: {error}") from error
        if completed.returncode != 0:
            raise FetchError(f"{url}: curl fallback failed: {completed.stderr.strip()}")
        if marker not in completed.stdout:
            raise FetchError(f"{url}: curl fallback returned malformed output")
        text, metadata = completed.stdout.rsplit(marker, 1)
        final_url, _, content_type = metadata.partition("\t")
        self._check_for_block_page(text, content_type)
        return FetchResult(
            requested_url=url,
            final_url=final_url or url,
            content_type=content_type,
            text=text,
        )

    @staticmethod
    def _check_for_block_page(text: str, content_type: str) -> None:
        if "html" not in content_type.casefold():
            return
        lowered = text[:200_000].casefold()
        marker = next((item for item in BLOCK_MARKERS if item in lowered), None)
        if marker:
            raise FetchError(f"site returned a bot-protection page ({marker})")


class BrowserRenderer:
    """Render the small set of JavaScript-only career searches with local Chromium."""

    def __init__(self, timeout_seconds: int) -> None:
        self.timeout_seconds = timeout_seconds
        configured = os.getenv("BROWSER_EXECUTABLE", "").strip()
        candidates = (
            configured,
            shutil.which("chromium") or "",
            shutil.which("chromium-browser") or "",
            shutil.which("google-chrome") or "",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        )
        self.executable = next((item for item in candidates if item and Path(item).is_file()), "")
        # A stalled search must not block all other Chromium-backed employers.
        self._render_slots = threading.BoundedSemaphore(2)
        self.deadline: float | None = None

    def _remaining(self, url: str) -> float | None:
        if self.deadline is None:
            return None
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise FetchError(f"{url}: browser scan budget exhausted")
        return remaining

    def fetch(self, url: str) -> FetchResult:
        if not self.executable:
            raise FetchError(
                f"{url}: this source needs Chromium; set BROWSER_EXECUTABLE or use the Docker image"
            )
        command = [
            self.executable,
            "--headless=new",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--no-sandbox",
            "--incognito",
            "--virtual-time-budget=12000",
            "--dump-dom",
            url,
        ]
        for attempt in range(2):
            if attempt:
                delay = 1 + random.random() / 4
                remaining = self._remaining(url)
                if remaining is not None and remaining <= delay:
                    raise FetchError(f"{url}: browser scan budget too short for retry")
                time.sleep(delay)
            if not self._render_slots.acquire(timeout=self._remaining(url)):
                raise FetchError(f"{url}: browser scan budget exhausted waiting for a slot")
            try:
                # Chromium locks its profile even in incognito mode. Isolate each
                # process, including retries following a browser timeout.
                with tempfile.TemporaryDirectory(prefix="apm-chrome-", ignore_cleanup_errors=True) as profile:
                    remaining = self._remaining(url)
                    completed = subprocess.run(
                        [command[0], f"--user-data-dir={profile}", *command[1:]],
                        capture_output=True,
                        text=True,
                        timeout=min(self.timeout_seconds, remaining) if remaining else self.timeout_seconds,
                        check=False,
                    )
                html = completed.stdout.strip()
                if completed.returncode != 0 or not html:
                    detail = completed.stderr.strip().splitlines()[-1:] or ["empty browser response"]
                    raise FetchError(detail[0])
                HttpClient._check_for_block_page(html, "text/html")
                return FetchResult(
                    requested_url=url,
                    final_url=url,
                    content_type="text/html; charset=utf-8",
                    text=html,
                )
            except (OSError, subprocess.TimeoutExpired, FetchError) as error:
                if attempt:
                    raise FetchError(f"{url}: browser render failed after retry: {error}") from error
            finally:
                self._render_slots.release()
