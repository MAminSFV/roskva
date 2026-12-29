# SPDX-FileCopyrightText: 2026 M. Amin Safavi
# SPDX-License-Identifier: Apache-2.0
"""Bounded Python producer for the local Roskva agent."""
import collections
import json
import os
import queue
import select
import socket
import threading
import time


class Sender:
    """Only the drain thread touches the loopback socket. emit() takes ownership of a snapshot."""

    def __init__(self, *, capacity=256):
        self._port = int(os.environ.get("ROSKVA_PORT", "43190"))
        token = os.environ.get("ROSKVA_TOKEN", "")
        if not 1 <= self._port <= 65535:
            raise ValueError("ROSKVA_PORT must be a valid TCP port")
        if not 16 <= len(token) <= 256 or not all(33 <= ord(c) <= 126 for c in token):
            raise ValueError("ROSKVA_TOKEN must contain 16–256 printable non-space ASCII bytes")
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self._auth = token.encode("ascii") + b"\n"
        self._records = queue.Queue(capacity)
        self._loss = collections.Counter()
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._shutdown_at = 0.0
        self._thread = threading.Thread(target=self._drain, name="roskva-wire", daemon=True)
        self._thread.start()

    @staticmethod
    def _line(record):
        return (json.dumps(record, separators=(",", ":"), ensure_ascii=False,
                           allow_nan=False) + "\n").encode("utf-8")

    def _lost(self, reason, count=1):
        with self._lock:
            self._loss[reason] += count

    def emit(self, record):
        if self._closing.is_set():
            return False
        try:
            line = self._line(record)
            if len(line) > 32769:
                raise ValueError("record exceeds transport limit")
            self._records.put_nowait(line)
            return True
        except queue.Full:
            self._lost("producer_queue_full")
        except (ValueError, TypeError, UnicodeError, RecursionError):
            self._lost("producer_invalid_record")
        return False

    def close(self, timeout=0.5):
        self._shutdown_at = time.monotonic() + max(0, timeout)
        self._closing.set()
        self._thread.join(max(0, timeout))

    def _connect(self):
        sock = socket.create_connection(("127.0.0.1", self._port), timeout=0.25)
        try:
            sock.sendall(self._auth)
            reply = bytearray()
            while len(reply) < 3:
                chunk = sock.recv(3 - len(reply))
                if not chunk:
                    break
                reply.extend(chunk)
            if reply != b"OK\n":
                raise ConnectionError("local agent rejected producer")
            return sock
        except Exception:
            sock.close()
            raise

    def _drain(self):
        sock = None
        # POSIX select() rejects descriptor numbers above FD_SETSIZE, which
        # can occur when reconnecting inside a busy ROS process. Windows
        # select() counts the sockets in the set instead of their numbers.
        poller = select.poll() if hasattr(select, "poll") else None
        try:
            while True:
                if self._closing.is_set():
                    with self._lock:
                        empty = self._records.empty() and not self._loss
                    if empty or time.monotonic() >= self._shutdown_at:
                        return
                try:
                    if sock is None:
                        sock = self._connect()
                        if poller is not None:
                            poller.register(sock, select.POLLIN)
                        sock.sendall(self._line({"type": "health", "reason": "producer_connected",
                                                 "count": 1}))
                    with self._lock:
                        losses = self._loss
                        self._loss = collections.Counter()
                    while losses:
                        reason = next(iter(losses))
                        try:
                            sock.sendall(self._line({"type": "health", "reason": reason,
                                                     "count": losses[reason]}))
                        except OSError:
                            with self._lock:
                                self._loss.update(losses)
                            raise
                        del losses[reason]
                    try:
                        line = self._records.get(timeout=0.05)
                    except queue.Empty:
                        # An idle producer must notice a restarted local agent even when
                        # the next callback is minutes away. The server sends only OK.
                        ready = poller.poll(0) if poller is not None else select.select([sock], [], [], 0)[0]
                        if ready:
                            self._lost("producer_connection_gap")
                            raise ConnectionError("producer session ended")
                        continue
                    try:
                        sock.sendall(line)
                    except OSError:
                        # No application-level acknowledgement. Retrying could duplicate a span.
                        self._lost("producer_uncertain_delivery")
                        raise
                except OSError:
                    if sock is not None:
                        if poller is not None:
                            poller.unregister(sock)
                        sock.close()
                        sock = None
                    time.sleep(0.1)
        finally:
            if sock is not None:
                sock.close()
