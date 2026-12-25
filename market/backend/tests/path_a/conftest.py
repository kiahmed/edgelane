"""Path A tests never touch the network (P1 brief: "no live network").

Any TCP/UDP connect, UDP send or DNS lookup from a Path A test raises, so a forgotten real
client (Tradier, an LLM, Supabase) fails the suite instead of reaching out.
Unix sockets (the asyncio self-pipe) are left alone. Tests that need a resolver
or a transport inject a fake (see test_research_guards.py).
"""
import socket

import pytest


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def _guard(sock, real, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise NetworkBlocked(f"Path A tests may not open network connections: {address!r}")
        return real(sock, address)

    def connect(self, address):
        return _guard(self, real_connect, address)

    def connect_ex(self, address):
        return _guard(self, real_connect_ex, address)

    real_sendto = socket.socket.sendto
    real_sendmsg = socket.socket.sendmsg

    def sendto(self, data, *args):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise NetworkBlocked(f"Path A tests may not send datagrams: {args[-1:]!r}")
        return real_sendto(self, data, *args)

    def sendmsg(self, buffers, *args):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise NetworkBlocked("Path A tests may not send datagrams (sendmsg)")
        return real_sendmsg(self, buffers, *args)

    def getaddrinfo(*args, **kwargs):
        raise NetworkBlocked(f"Path A tests may not resolve names: {args[:2]!r}")

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket.socket, "sendto", sendto)
    monkeypatch.setattr(socket.socket, "sendmsg", sendmsg)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield


@pytest.fixture(autouse=True)
def _prices_as_of_2026(monkeypatch):
    """LLM prices are dated (research.PRICE_CHANGES): tests read the price list as of
    one fixed day, so a suite that is green today is green after a price change."""
    from datetime import date
    from app.path_a import research
    monkeypatch.setattr(research, "_today", lambda: date(2026, 12, 24))
