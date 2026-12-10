"""Tests for the mirrored, checksum-checked downloads of the source archives.

download.osgeo.org at times answers 502 with an error page, or stalls. Both
the pyproj wheel build and install-proj.sh try each mirror of an archive in
turn, and keep only a download with the pinned SHA-256.
"""

import hashlib
import shutil
import ssl
import subprocess
import threading
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple

import pytest

from scripts import fetch_pyproj_sources as sources

ROOT = Path(__file__).resolve().parents[1]
INSTALL_PROJ = ROOT / ".devcontainer/install-proj.sh"

ARCHIVE = b"the pinned archive" * 1024
SHA256 = hashlib.sha256(ARCHIVE).hexdigest()
ERROR_PAGE = b"<html><h1>502 Bad Gateway</h1></html>"

needs_curl = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "curl", "sha256sum")),
    reason="needs bash, curl and sha256sum",
)


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    # Behind a proxy, urllib would send the local server's requests to it.
    monkeypatch.setenv("no_proxy", "*")


class Certificate(NamedTuple):
    """A server certificate for 127.0.0.1, and the CA that signed it."""

    certificate: Path
    key: Path
    authority: Path


@pytest.fixture(scope="module")
def proxy_certificate(tmp_path_factory: pytest.TempPathFactory) -> Certificate:
    """A certificate as a proxy that inspects TLS signs it.

    It is valid, but has no Authority Key Identifier.
    """
    if shutil.which("openssl") is None:
        pytest.skip("needs openssl")
    directory = tmp_path_factory.mktemp("proxy-certificate")

    def openssl(*arguments: str) -> None:
        subprocess.run(
            ["openssl", *arguments], cwd=directory, check=True, capture_output=True
        )

    key = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")
    openssl(
        *("req", "-x509", *key, "-keyout", "ca.key", "-out", "ca.pem", "-days", "2"),
        *("-subj", "/CN=a proxy that inspects TLS"),
        *("-addext", "basicConstraints=critical,CA:TRUE"),
        *("-addext", "keyUsage=critical,keyCertSign,cRLSign"),
    )
    openssl(
        *("req", *key, "-keyout", "leaf.key", "-out", "leaf.csr"),
        *("-subj", "/CN=127.0.0.1"),
    )
    (directory / "extensions").write_text(
        "subjectAltName=IP:127.0.0.1\nauthorityKeyIdentifier=none\n", encoding="utf-8"
    )
    openssl(
        *("x509", "-req", "-in", "leaf.csr", "-out", "leaf.pem", "-days", "2"),
        *("-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial"),
        *("-extfile", "extensions"),
    )
    return Certificate(
        directory / "leaf.pem", directory / "leaf.key", directory / "ca.pem"
    )


@contextmanager
def _serve(
    routes: dict[str, tuple[int, bytes]],
    trickled: str | None = None,
    certificate: Certificate | None = None,
) -> Iterator[tuple[str, list[str]]]:
    """Serve the routes; the trickled one a byte at a time, 50 bytes a second.

    Over TLS when given a certificate.
    """
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            seen.append(self.path)
            status, body = routes[self.path]
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path != trickled:
                self.wfile.write(body)
                return
            # Until the client gives it up. A client that never does, blocked
            # in a read no byte ends, is recorded, and the test fails on it.
            deadline = time.monotonic() + 5
            try:
                for byte in body:
                    if time.monotonic() > deadline:
                        seen.append(f"{self.path} was never given up")
                        break
                    self.wfile.write(bytes([byte]))
                    time.sleep(0.02)
            except OSError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    scheme = "http"
    if certificate is not None:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        # Python's default already; stated so that code scanning can see it.
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(certificate.certificate, certificate.key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield f"{scheme}://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_fetch_passes_over_an_error_page_and_a_wrong_archive(tmp_path: Path) -> None:
    routes = {
        "/down": (502, ERROR_PAGE),
        # What a bare curl saved as the archive: an error page answered as 200.
        "/wrong": (200, ERROR_PAGE),
        "/good": (200, ARCHIVE),
    }
    destination = tmp_path / "archives/tiff.tar.gz"
    with _serve(routes) as (base, seen):
        delivered = sources.fetch(
            [f"{base}/down", f"{base}/wrong", f"{base}/good"], SHA256, destination
        )

    assert delivered == f"{base}/good"
    assert seen == ["/down", "/wrong", "/good"]
    assert destination.read_bytes() == ARCHIVE
    assert [path.name for path in destination.parent.iterdir()] == ["tiff.tar.gz"]


def test_fetch_leaves_no_archive_when_no_mirror_delivers_it(tmp_path: Path) -> None:
    destination = tmp_path / "tiff.tar.gz"
    # One from an earlier attempt, which the build script would use unchecked.
    destination.write_bytes(ERROR_PAGE)
    routes = {"/down": (502, ERROR_PAGE), "/wrong": (200, ERROR_PAGE)}
    with (
        _serve(routes) as (base, _),
        pytest.raises(SystemExit) as raised,
    ):
        sources.fetch([f"{base}/down", f"{base}/wrong"], SHA256, destination)

    message = str(raised.value)
    assert f"{base}/down: HTTP Error 502" in message
    assert f"{base}/wrong: SHA-256 is {hashlib.sha256(ERROR_PAGE).hexdigest()}" in (
        message
    )
    assert list(tmp_path.iterdir()) == []


def test_fetch_gives_up_a_mirror_that_trickles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every byte arrives within the read timeout, so that never ends it."""
    monkeypatch.setattr(sources, "SPEED_TIME", 0.5)
    monkeypatch.setattr(sources, "LOW_SPEED_LIMIT", 1000)
    destination = tmp_path / "tiff.tar.gz"
    routes = {"/slow": (200, ARCHIVE), "/good": (200, ARCHIVE)}
    with _serve(routes, trickled="/slow") as (base, seen):
        delivered = sources.fetch([f"{base}/slow", f"{base}/good"], SHA256, destination)

    assert delivered == f"{base}/good"
    assert seen == ["/slow", "/good"]
    assert destination.read_bytes() == ARCHIVE
    assert f"{base}/slow: slower than 1000 bytes a second" in capsys.readouterr().err


def test_fetch_accepts_the_certificate_of_a_proxy_that_inspects_tls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proxy_certificate: Certificate
) -> None:
    """Python 3.13 refuses it for its missing Authority Key Identifier."""
    # As update-ca-certificates does with the proxy's root CA in the image.
    monkeypatch.setenv("SSL_CERT_FILE", str(proxy_certificate.authority))
    destination = tmp_path / "tiff.tar.gz"
    with _serve({"/good": (200, ARCHIVE)}, certificate=proxy_certificate) as (base, _):
        # Or the test would pass with nothing relaxed.
        with pytest.raises(OSError, match="Missing Authority Key Identifier"):
            urllib.request.urlopen(f"{base}/good", timeout=5)
        assert sources.fetch([f"{base}/good"], SHA256, destination) == f"{base}/good"

    assert destination.read_bytes() == ARCHIVE


def test_fetch_still_refuses_an_untrusted_issuer_and_another_host_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proxy_certificate: Certificate
) -> None:
    destination = tmp_path / "tiff.tar.gz"
    with _serve({"/good": (200, ARCHIVE)}, certificate=proxy_certificate) as (base, _):
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        with pytest.raises(SystemExit, match="unable to get local issuer"):
            sources.fetch([f"{base}/good"], SHA256, destination)

        monkeypatch.setenv("SSL_CERT_FILE", str(proxy_certificate.authority))
        other = base.replace("127.0.0.1", "localhost")
        with pytest.raises(SystemExit, match="Hostname mismatch"):
            sources.fetch([f"{other}/good"], SHA256, destination)

    assert not destination.exists()


def _run_main(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, libtiff: str | None
) -> list[tuple[str, str, str]]:
    """What main() fetches: each archive's name, SHA-256 and first mirror."""
    fetched: list[tuple[str, str, str]] = []

    def fetch(urls: list[str], sha256: str, destination: Path) -> str:
        assert destination.parent == tmp_path / "archives"
        fetched.append((destination.name, sha256, urls[0]))
        return urls[0]

    arguments = ["fetch_pyproj_sources.py", str(tmp_path / "archives")]
    if libtiff is not None:
        build_script = tmp_path / "proj-compile-wheels.sh"
        build_script.write_text(
            f"SQLITE_VERSION=3530400\nLIBTIFF_VERSION={libtiff}\n", encoding="utf-8"
        )
        arguments += ["--build-script", str(build_script)]
    monkeypatch.setattr(sources, "fetch", fetch)
    monkeypatch.setattr("sys.argv", arguments)
    monkeypatch.setenv("PROJ_VERSION", "9.9.9")
    monkeypatch.setenv("PROJ_SHA256", "f" * 64)
    sources.main()
    return fetched


def test_main_names_the_archives_as_the_build_script_looks_for_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    proj = ("proj-9.9.9.tar.gz", "f" * 64, sources.proj_urls("9.9.9")[0])
    # Windows: vcpkg provides libtiff, so no build script is named.
    assert _run_main(monkeypatch, tmp_path, None) == [proj]
    assert _run_main(monkeypatch, tmp_path, sources.LIBTIFF_VERSION) == [
        proj,
        (
            f"tiff-{sources.LIBTIFF_VERSION}.tar.gz",
            sources.LIBTIFF_SHA256,
            sources.libtiff_urls(sources.LIBTIFF_VERSION)[0],
        ),
    ]


def test_main_refuses_a_libtiff_release_without_a_pinned_checksum(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Or pyproj's build script would download its libtiff unchecked."""
    with pytest.raises(SystemExit) as raised:
        _run_main(monkeypatch, tmp_path, "9.9.9")
    assert "builds libtiff 9.9.9" in str(raised.value)
    assert f"is for {sources.LIBTIFF_VERSION}" in str(raised.value)


def _install_proj_fetch(
    output: Path, sha256: str, *urls: str
) -> subprocess.CompletedProcess[str]:
    """Run install-proj.sh's fetch function on its own."""
    text = INSTALL_PROJ.read_text(encoding="utf-8")
    body = text.split("\nfetch() {\n", 1)[1].split("\n}\n", 1)[0]
    code = f'set -euo pipefail\nfetch() {{\n{body}\n}}\nfetch "$@"\n'
    return subprocess.run(
        ["bash", "-c", code, "fetch", str(output), sha256, *urls],
        capture_output=True,
        text=True,
        check=False,
    )


@needs_curl
def test_install_proj_fetch_passes_over_a_mirror_with_the_wrong_archive(
    tmp_path: Path,
) -> None:
    wrong = tmp_path / "wrong.tar.gz"
    wrong.write_bytes(ERROR_PAGE)
    good = tmp_path / "good.tar.gz"
    good.write_bytes(ARCHIVE)
    missing = tmp_path / "missing.tar.gz"
    output = tmp_path / "proj.tar.gz"

    result = _install_proj_fetch(
        output, SHA256, missing.as_uri(), wrong.as_uri(), good.as_uri()
    )

    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == ARCHIVE
    assert f"download failed, trying next mirror: {missing.as_uri()}" in result.stderr
    assert f"SHA-256 is {hashlib.sha256(ERROR_PAGE).hexdigest()}" in result.stderr
    assert f"from {good.as_uri()}" in result.stdout


@needs_curl
def test_install_proj_fetch_fails_when_no_mirror_has_the_pinned_archive(
    tmp_path: Path,
) -> None:
    wrong = tmp_path / "wrong.tar.gz"
    wrong.write_bytes(ERROR_PAGE)
    output = tmp_path / "proj.tar.gz"

    result = _install_proj_fetch(output, SHA256, wrong.as_uri())

    assert result.returncode != 0
    assert f"no mirror delivered {output}" in result.stderr
    assert not output.exists()
