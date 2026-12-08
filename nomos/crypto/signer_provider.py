# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""
Signer providers: signing without private keys on pod filesystems.

`SignerProvider` is the single signing interface for council writs, ledger
entries, and executor evidence. Implementations:

- InMemorySigner   — wraps an in-memory KeyPair (tests, ephemeral dev)
- LocalFileSigner  — wraps CouncilKeyManager's on-disk key (dev/back-compat)
- VaultTransitSigner — Vault transit engine; private key bytes never leave
  Vault. Auth: kubernetes (projected SA token) or AppRole fallback.

Vault HTTP calls are synchronous by design: signing happens inside
thread-offloaded paths (ledger append transactions, writ minting via
asyncio.to_thread), never directly on the event loop.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import http.client
import io
import json
import logging
import os
import socket
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Protocol, runtime_checkable

from nomos.config.settings import SigningConfig
from nomos.crypto.key_manager import CouncilKeyManager
from nomos.level_0.crypto.signing import KeyPair, Signature, Signer
from nomos_runtime import (
    ClientTLSConfig,
    require_secure_url,
    strict_transport_profile,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class SignerProvider(Protocol):
    """Signing interface that never exposes private key material."""

    @property
    def key_id(self) -> str: ...

    def sign(self, payload: bytes) -> Signature: ...

    def public_key_bytes(self) -> bytes: ...

    def fingerprint(self) -> str: ...


class InMemorySigner:
    """Wraps a KeyPair held in memory. For tests and ephemeral dev use."""

    def __init__(self, key_pair: KeyPair | None = None):
        self._key_pair = key_pair or KeyPair.generate()
        self._signer = Signer(self._key_pair)

    @property
    def key_id(self) -> str:
        return self._key_pair.key_id

    @property
    def key_pair(self) -> KeyPair:
        return self._key_pair

    def sign(self, payload: bytes) -> Signature:
        return self._signer.sign(payload)

    def public_key_bytes(self) -> bytes:
        return self._key_pair.public_key

    def fingerprint(self) -> str:
        return self._key_pair.fingerprint()


class LocalFileSigner:
    """Wraps the existing on-disk CouncilKeyManager. Development back-compat."""

    def __init__(self, key_dir: str):
        self._manager = CouncilKeyManager(key_dir)
        self._manager.load_or_generate()
        self._signer = Signer(self._manager.key_pair)

    @property
    def key_id(self) -> str:
        return self._manager.key_pair.key_id

    @property
    def key_pair(self) -> KeyPair:
        return self._manager.key_pair

    @property
    def key_manager(self) -> CouncilKeyManager:
        return self._manager

    def sign(self, payload: bytes) -> Signature:
        return self._signer.sign(payload)

    def public_key_bytes(self) -> bytes:
        return self._manager.key_pair.public_key

    def fingerprint(self) -> str:
        return self._manager.key_pair.fingerprint()


class VaultSignerError(Exception):
    """Raised when Vault signing or key retrieval fails (callers fail closed)."""


# These exceptions may indicate an idle connection closed before a new send.
# They are not safe retry signals while parsing response headers or the body.
_STALE_SEND_ERRORS = (
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


def _environment_proxy(target: urllib.parse.SplitResult) -> urllib.parse.SplitResult | None:
    """The proxy urllib would use for ``target``: *_PROXY, unless NO_PROXY covers the host."""
    host = target.hostname or ""
    if urllib.request.proxy_bypass(host if target.port is None else f"{host}:{target.port}"):
        return None
    proxy = urllib.request.getproxies().get(target.scheme)
    if not proxy:
        return None
    return urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")


def _proxy_authorization(proxy: urllib.parse.SplitResult) -> dict[str, str]:
    if proxy.username is None:
        return {}
    user = urllib.parse.unquote(proxy.username)
    password = urllib.parse.unquote(proxy.password or "")
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Proxy-Authorization": f"Basic {token}"}


class _DeadlineReader(io.RawIOBase):
    """The bytes arriving on a socket, read no later than a deadline.

    The socket timeout bounds one read. A response that arrives a little at a
    time never reaches it, however long the whole takes, so each read is also
    held to the deadline of the exchange it belongs to.
    """

    def __init__(self, sock: socket.socket, timeout: float, deadline: float):
        self._sock, self._timeout, self._deadline = sock, timeout, deadline
        # The socket's own unbuffered file. While it is open the socket stays
        # open, which a response that ends its connection relies on: the
        # connection is closed as soon as the headers say so, before the body
        # is read.
        self._raw = sock.makefile("rb", buffering=0)

    def makefile(self, mode: str) -> io.BufferedReader:
        """The file HTTPResponse reads from, which it asks its socket for."""
        return io.BufferedReader(self)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int | None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("response not complete by its deadline")
        if remaining >= self._timeout:
            return self._raw.readinto(buffer)
        self._sock.settimeout(remaining)
        try:
            return self._raw.readinto(buffer)
        finally:
            self._sock.settimeout(self._timeout)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _VaultHTTPResponse(http.client.HTTPResponse):
    """Tell an exchange that got no response bytes from one that got some."""

    def __init__(self, sock, *args, timeout: float, deadline: float, **kwargs):
        # Status line, headers and body are all read through the file opened
        # here, so the deadline covers the response from its first byte to its
        # last.
        reader = _DeadlineReader(sock, timeout, deadline)
        super().__init__(reader, *args, **kwargs)  # type: ignore[arg-type]

    def _read_status(self):
        if not getattr(self, "_status_received", False):
            try:
                # Wait for the first response byte without consuming it.
                self.fp.peek(1)
            except ConnectionResetError as exc:
                # A reset before any response byte is the same stale-connection
                # signal as a clean close. Once a byte has arrived it is not.
                raise http.client.RemoteDisconnected(
                    "Connection reset before any response"
                ) from exc
        try:
            result = super()._read_status()
        except http.client.RemoteDisconnected as exc:
            # HTTPResponse.begin loops after 100 Continue. A later empty status
            # line is not proof that this exchange received no response bytes.
            if getattr(self, "_status_received", False):
                raise http.client.BadStatusLine("EOF after interim HTTP status") from exc
            raise
        self._status_received = True
        return result


class VaultTransitSigner:
    """Ed25519 signing through the Vault transit engine.

    The private key lives in Vault; this signer only ever sees signatures and
    the public key. The client token is obtained via kubernetes auth (projected
    service-account JWT) when a role is configured, else AppRole. A 403 on any
    call triggers one re-login + retry (tokens expire).
    """

    def __init__(self, config: SigningConfig, key_id: str):
        if not key_id:
            raise ValueError("VaultTransitSigner requires a key id")
        if not config.vault_addr:
            raise ValueError("VaultTransitSigner requires vault_addr (NOMOS_VAULT_ADDR)")
        self._config = config
        self._key_id = key_id
        self._token: str | None = None
        self._login_lock = threading.Lock()
        self._public_key: bytes | None = None
        # One kept-alive connection per calling thread. A sign made while the
        # ledger chain is locked should cost a request, not a connection setup.
        self._local = threading.local()
        self._tls = ClientTLSConfig.from_env("NOMOS_VAULT")
        require_secure_url(
            config.vault_addr,
            tls=self._tls,
            label="NOMOS_VAULT_ADDR",
            strict=strict_transport_profile(os.environ.get("NOMOS_DEPLOY_PROFILE")),
        )

    @property
    def key_id(self) -> str:
        return self._key_id

    def sign(self, payload: bytes) -> Signature:
        encoded = base64.b64encode(payload).decode()
        result = self._request_with_reauth(
            "POST",
            f"v1/{self._config.vault_transit_mount}/sign/{self._key_id}",
            {"input": encoded},
        )
        raw = result.get("data", {}).get("signature", "")
        # Format: "vault:v<keyversion>:<base64 signature>"
        try:
            sig_b64 = raw.rsplit(":", 1)[1]
            sig_bytes = base64.b64decode(sig_b64)
        except (IndexError, ValueError) as exc:
            raise VaultSignerError(f"unexpected vault signature format: {raw!r}") from exc
        return Signature(signer_id=self._key_id, signature_bytes=sig_bytes)

    def public_key_bytes(self) -> bytes:
        if self._public_key is None:
            metadata = self._key_metadata()
            keys = metadata.get("keys", {})
            latest = str(metadata.get("latest_version", "")) or (max(keys, key=int) if keys else "")
            entry = keys.get(latest) or {}
            public_b64 = entry.get("public_key", "")
            if not public_b64:
                raise VaultSignerError(f"vault key {self._key_id} has no public_key")
            self._public_key = base64.b64decode(public_b64)
        return self._public_key

    def ledger_public_keys(self) -> tuple[bytes, ...]:
        """Return the retained public key versions for ledger verification.

        Ledger signatures keep their stable signer ID across rotation, so
        previously stored entries must still verify against the older keys.
        """
        keys = self._key_metadata().get("keys", {})
        if not keys:
            raise VaultSignerError(f"vault key {self._key_id} has no public key versions")
        return tuple(
            base64.b64decode(entry.get("public_key", ""), validate=True) for entry in keys.values()
        )

    def _key_metadata(self) -> dict:
        result = self._request_with_reauth(
            "GET", f"v1/{self._config.vault_transit_mount}/keys/{self._key_id}", None
        )
        metadata = result.get("data")
        if not isinstance(metadata, dict):
            raise VaultSignerError(f"vault key {self._key_id} returned invalid key metadata")
        return metadata

    def fingerprint(self) -> str:
        return hashlib.sha256(self.public_key_bytes()).hexdigest()

    # ── internals ──────────────────────────────────────────────────────

    def _login(self) -> str:
        cfg = self._config
        if cfg.vault_k8s_role:
            jwt = Path(cfg.vault_k8s_token_path).read_text().strip()
            path, body = "v1/auth/kubernetes/login", {"role": cfg.vault_k8s_role, "jwt": jwt}
        elif cfg.vault_role_id:
            path, body = (
                "v1/auth/approle/login",
                {"role_id": cfg.vault_role_id, "secret_id": cfg.vault_secret_id},
            )
        else:
            raise VaultSignerError(
                "no Vault auth configured: set NOMOS_VAULT_K8S_ROLE or VAULT_ROLE_ID"
            )
        result = self._request("POST", path, body, token=None, replay_safe=False)
        token = str(result.get("auth", {}).get("client_token", ""))
        if not token:
            raise VaultSignerError("vault login returned no client_token")
        return token

    def _request_with_reauth(self, method: str, path: str, body: dict | None) -> dict:
        token = self._token or self._fresh_token(stale=None)
        try:
            return self._request(method, path, body, token=token)
        except VaultSignerError as exc:
            if "403" not in str(exc):
                raise
            logger.info("vault token rejected; re-authenticating")
            return self._request(method, path, body, token=self._fresh_token(stale=token))

    def _fresh_token(self, stale: str | None) -> str:
        """Log in unless another thread already replaced the stale token."""
        with self._login_lock:
            if self._token is None or self._token == stale:
                self._token = self._login()
            return self._token

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None,
        *,
        token: str | None,
        replay_safe: bool = True,
    ) -> dict:
        addr = self._config.vault_addr.rstrip("/")
        if not addr.startswith(("https://", "http://")):
            raise VaultSignerError(f"vault_addr must be http(s), got {addr!r}")
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Vault-Token"] = token
        if self._config.vault_namespace:
            headers["X-Vault-Namespace"] = self._config.vault_namespace
        data = json.dumps(body).encode() if body is not None else None
        try:
            status, raw = self._send(method, path, headers, data, replay_safe=replay_safe)
            if status >= 300:
                # Redirects are rejected: a request carrying the Vault token is
                # never replayed against another address.
                raise VaultSignerError(f"vault {method} {path} failed: {status}")
            result: dict = json.loads(raw or b"{}")
            return result
        except (http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
            raise VaultSignerError(f"vault {method} {path} failed: {exc}") from exc

    def _send(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        data: bytes | None,
        *,
        replay_safe: bool = True,
    ) -> tuple[int, bytes]:
        """One HTTP exchange on this thread's kept-alive connection.

        A kept-alive connection can be closed by the far end while idle, which
        shows up as a failure to send or as a close before any response. Only
        then, and only for requests that are safe to repeat, is the exchange
        tried once more on a new connection:

        - transit sign and key read are safe to repeat: an Ed25519 signature
          over the same bytes is the same signature and changes nothing in Vault;
        - login is not (it mints a token and can consume a limited-use secret
          id), so it always goes out on a fresh connection and is never repeated;
        - a timeout, or a failure after response bytes arrived, is never repeated.

        The exchange has a deadline as well as the timeout on each socket
        operation: one ``timeout_s`` to send the request and receive the first
        byte of the response, and one more to receive the rest. A response not
        complete by then fails like any other timeout, and its connection is
        closed.
        """
        parts = urllib.parse.urlsplit(self._config.vault_addr)
        target = f"{parts.path.rstrip('/')}/{path}"
        deadline = time.monotonic() + 2 * self._config.timeout_s
        if not replay_safe:
            self._close_connection()
        reused = getattr(self._local, "connection", None) is not None
        for attempt in range(2):
            may_retry = reused and replay_safe and attempt == 0
            try:
                connection = self._begin(parts, method, target, headers, data, deadline)
            except _STALE_SEND_ERRORS:
                self._close_connection()
                if may_retry:
                    continue
                raise
            except (http.client.HTTPException, OSError):
                self._close_connection()
                raise
            try:
                # getresponse parses headers as well as the status line. A
                # reset here may follow a valid status; only an empty response
                # can be classified as a stale connection and retried.
                response = connection.getresponse()
            except http.client.RemoteDisconnected:
                self._close_connection()
                if may_retry:
                    continue
                raise
            except (http.client.HTTPException, OSError):
                self._close_connection()
                raise
            break
        # A response has started. Whatever happens while reading it, the request
        # reached Vault, so nothing from here on is repeated.
        try:
            return response.status, response.read()
        except (http.client.HTTPException, OSError):
            self._close_connection()
            raise

    def _begin(
        self,
        parts: urllib.parse.SplitResult,
        method: str,
        target: str,
        headers: dict[str, str],
        data: bytes | None,
        deadline: float,
    ) -> http.client.HTTPConnection:
        """Send the request without parsing any response bytes."""
        connection: http.client.HTTPConnection | None = getattr(self._local, "connection", None)
        if connection is None:
            connection = self._connect(parts)
            self._local.connection = connection
        connection.response_class = functools.partial(  # type: ignore[assignment]
            _VaultHTTPResponse, timeout=self._config.timeout_s, deadline=deadline
        )
        forward: tuple[str, dict[str, str]] | None = getattr(self._local, "forward", None)
        if forward is not None:
            # Plain HTTP through a forward proxy: the proxy needs the full URL.
            origin, proxy_headers = forward
            target, headers = f"{origin}{target}", {**headers, **proxy_headers}
        connection.request(method, target, body=data, headers=headers)
        return connection

    def _connect(self, parts: urllib.parse.SplitResult) -> http.client.HTTPConnection:
        """New connection to Vault, through the environment's proxy when one applies.

        Matches the urllib transport this replaced: HTTPS_PROXY / HTTP_PROXY and
        NO_PROXY are honoured. An https address is reached through a CONNECT
        tunnel, so TLS still terminates at Vault and the proxy never sees the
        token; an http address is forwarded by the proxy.
        """
        timeout = self._config.timeout_s
        host = parts.hostname or ""
        proxy = _environment_proxy(parts)
        self._local.forward = None
        if proxy is not None and proxy.scheme != "http":
            # The connection to the proxy below is plain TCP, CONNECT included.
            # A proxy that asks for TLS is refused before its credentials, or
            # anything else, are sent to it unencrypted.
            raise VaultSignerError(
                f"{proxy.scheme}:// proxy for Vault is not supported; use an http:// proxy URL"
            )
        # NOMOS_VAULT_TLS_*: the CA to verify Vault against and the client
        # certificate to present. None keeps the default trust store.
        context = self._tls.urllib_context()
        if proxy is None:
            if parts.scheme == "https":
                return http.client.HTTPSConnection(
                    host, parts.port, timeout=timeout, context=context
                )
            return http.client.HTTPConnection(host, parts.port, timeout=timeout)
        if parts.scheme == "https":
            # The context is used for the TLS session inside the tunnel, which
            # ends at Vault.
            tunnel = http.client.HTTPSConnection(
                proxy.hostname or "", proxy.port, timeout=timeout, context=context
            )
            tunnel.set_tunnel(host, parts.port or 443, headers=_proxy_authorization(proxy))
            return tunnel
        origin = f"http://{parts.netloc.rpartition('@')[2]}"
        self._local.forward = (origin, _proxy_authorization(proxy))
        return http.client.HTTPConnection(proxy.hostname or "", proxy.port, timeout=timeout)

    def _close_connection(self) -> None:
        connection = getattr(self._local, "connection", None)
        self._local.connection = None
        if connection is not None:
            connection.close()


def create_signer(
    config: SigningConfig,
    *,
    key_id: str,
    local_key_dir: str = "",
) -> SignerProvider:
    """Build the configured signer.

    provider=vault → VaultTransitSigner(key_id). provider=local → on-disk
    LocalFileSigner when a key directory is configured, else an in-memory
    signer (ephemeral; fine for tests, wrong for multi-replica production).
    """
    if config.provider == "vault":
        return VaultTransitSigner(config, key_id)
    if local_key_dir:
        return LocalFileSigner(local_key_dir)
    logger.warning(
        "signing.provider=local with no key directory — using an ephemeral in-memory "
        "key; signatures will not verify across restarts or replicas"
    )
    return InMemorySigner()
