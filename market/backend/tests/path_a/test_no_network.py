import socket

import pytest

from tests.path_a.conftest import NetworkBlocked


def test_tcp_connect_is_blocked():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(NetworkBlocked):
            s.connect(("93.184.216.34", 443))
    finally:
        s.close()


def test_udp_send_is_blocked():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        with pytest.raises(NetworkBlocked):
            s.sendto(b"x", ("192.0.2.1", 53))  # TEST-NET, never routed
    finally:
        s.close()


def test_dns_is_blocked():
    with pytest.raises(NetworkBlocked):
        socket.getaddrinfo("example.com", 443)


async def test_asyncio_still_works():
    import asyncio
    await asyncio.sleep(0)
