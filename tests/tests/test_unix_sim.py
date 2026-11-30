import errno
import socket
import time
from unittest import TestCase, SkipTest
from tcphost import TCPHost
import uscard

# TCPHost has no close(), so every test gets its own port
_next_port = [18900]


def localhost(port):
    return socket.getaddrinfo("127.0.0.1", port)[0][-1]


def host_and_client():
    port = _next_port[0]
    _next_port[0] += 1
    host = TCPHost(port)
    client = socket.socket()
    client.connect(localhost(port))
    # a regression must fail the test, not block it forever in recv
    client.settimeout(2)
    wait(host.isconnected)
    return host, client


def wait(cond, timeout=2):
    end = time.time() + timeout
    while not cond():
        if time.time() > end:
            raise AssertionError("timeout")
        time.sleep(0.01)


def closed_port():
    """A local port that refuses connections, outside the 189xx TCPHost ports"""
    for port in range(18980, 19000):
        s = socket.socket()
        try:
            s.connect(localhost(port))
        except OSError:
            return port
        finally:
            s.close()
    raise AssertionError("no closed port in 18980-18999")


class TCPHostTest(TestCase):
    def test_idle_without_client(self):
        host = TCPHost(_next_port[0])
        _next_port[0] += 1
        self.assertFalse(host.isconnected())
        self.assertEqual(host.any(), 0)
        self.assertIsNone(host.read())
        # write and readinto return 0 only because their bare `except:`
        # (libs/unix/tcphost.py:75, :81) swallows the AttributeError of
        # `None.write` and the TypeError of `len(None)`
        self.assertEqual(host.write(b"data"), 0)
        self.assertEqual(host.readinto(bytearray(4)), 0)

    def test_partial_reads_keep_the_rest(self):
        host, client = host_and_client()
        client.send(b"hello world")
        wait(lambda: host.any() == 11)
        self.assertEqual(host.read(5), b"hello")
        self.assertEqual(host.any(), 6)
        # asking for more than is buffered returns what is there, no waiting
        self.assertEqual(host.read(100), b" world")
        self.assertEqual(host.any(), 0)
        client.send(b"again")
        wait(lambda: host.any() == 5)
        self.assertEqual(host.read(), b"again")
        # uart.read() returns None when there is nothing
        self.assertIsNone(host.read())
        self.assertIsNone(host.read(5))

    def test_readinto_does_not_overflow_buffer(self):
        host, client = host_and_client()
        client.send(b"abcdef")
        wait(lambda: host.any() == 6)
        buf = bytearray(4)
        self.assertEqual(host.readinto(buf), 4)
        self.assertEqual(bytes(buf), b"abcd")
        self.assertEqual(host.any(), 2)
        big = bytearray(10)
        self.assertEqual(host.readinto(big), 2)
        self.assertEqual(bytes(big[:2]), b"ef")
        # nothing left - no exception, no bytes
        self.assertEqual(host.readinto(bytearray(4)), 0)

    def test_write_reaches_client(self):
        host, client = host_and_client()
        self.assertEqual(host.write(b"resp"), 4)
        self.assertEqual(client.recv(10), b"resp")

    def test_disconnect_and_reconnect(self):
        host, client = host_and_client()
        client.close()
        wait(lambda: not host.isconnected())
        self.assertEqual(host.write(b"z"), 0)
        client = socket.socket()
        client.connect(localhost(host.port))
        wait(host.isconnected)
        client.send(b"again")
        wait(lambda: host.any() == 5)
        self.assertEqual(host.read(), b"again")

    def test_port_in_use_is_reported(self):
        host, client = host_and_client()
        with self.assertRaises(OSError) as cm:
            TCPHost(host.port)
        self.assertEqual(cm.exception.args[0], errno.EADDRINUSE)


_hid = []


def hid_with_client():
    """USB_HID binds a fixed port and can't be closed, so it is shared"""
    if not _hid:
        import pyb

        try:
            hid = pyb.USB_HID()
        except OSError:
            raise SkipTest("USB_HID simulator port is busy")
        client = socket.socket()
        client.connect(localhost(8790))
        client.settimeout(2)
        wait(lambda: hid._host.isconnected())
        _hid.extend([hid, client])
    hid, client = _hid
    hid._host.read()  # drop leftovers of other tests
    return hid, client


class USBHIDSimTest(TestCase):
    def test_packet_semantics(self):
        hid, client = hid_with_client()
        # only exactly one 64 bytes packet is sent, shorter ones are dropped
        # but length is reported anyway (libs/unix/pyb.py:98-106)
        out = bytes(range(70))
        self.assertEqual(hid.send(b"s" * 10), 10)
        self.assertEqual(hid.send(out), 70)
        self.assertEqual(client.recv(100), out[:64])
        # a single packet (max 64 bytes) is received at a time
        inp = bytes(range(100, 200))
        client.send(inp)
        wait(lambda: hid._host.any() == 100)
        self.assertEqual(hid.recv(1000), inp[:64])
        hid._host.read()
        client.send(inp)
        wait(lambda: hid._host.any() == 100)
        buf = bytearray(10)
        self.assertEqual(hid.recv(buf), 10)
        self.assertEqual(bytes(buf), inp[:10])

    def test_recv_returns_one_report_per_call(self):
        """
        Like the firmware (micropython/ports/stm32/usbd_hid_interface.c:49-69),
        each `recv` takes one 64-byte report and copies at most what the
        caller asked for: the rest of that report is dropped ("rest is
        dropped", libs/unix/pyb.py:86-88), the next report is kept.
        """
        hid, client = hid_with_client()
        first, second = bytes(range(64)), bytes(range(64, 128))
        for size in (64, 10):
            client.send(first + second)
            wait(lambda: hid._host.any() == 128)
            self.assertEqual(hid.recv(size), first[:size])
            self.assertEqual(hid.recv(64), second)
            self.assertEqual(hid._host.any(), 0)
        # the same with a buffer smaller than the report
        client.send(first + second)
        wait(lambda: hid._host.any() == 128)
        buf = bytearray(10)
        self.assertEqual(hid.recv(buf), 10)
        self.assertEqual(bytes(buf), first[:10])
        self.assertEqual(hid.recv(64), second)

    def test_recv_without_data_raises_known_issue(self):
        """
        KNOWN ISSUE: `recv` raises TypeError when nothing was received.

        libs/unix/pyb.py:89 gets None from TCPHost.read(64) when the buffer is
        empty, then slices it (:91) or takes its length (:93). It also ignores
        `timeout`. The firmware waits up to `timeout` ms and then returns b""
        for an int argument or 0 for a buffer
        (micropython/ports/stm32/usb.c:911-924).

        Expected behaviour is b"" and 0 - when fixed, change the assertions.
        """
        hid, client = hid_with_client()
        self.assertEqual(hid._host.any(), 0)
        with self.assertRaises(TypeError):
            hid.recv(64, timeout=10)
        with self.assertRaises(TypeError):
            hid.recv(bytearray(8), timeout=10)


class USCardSimTest(TestCase):
    """
    uscard connects to a javacard simulator on 127.0.0.1:21111. The tests
    redirect that address to a port they control, so the result doesn't
    depend on whether a simulator happens to be running.
    """

    def connection_to(self, port):
        requested = []

        class RedirectedSocket:
            socket = socket.socket

            @staticmethod
            def getaddrinfo(host, p):
                requested.append((host, p))
                return socket.getaddrinfo("127.0.0.1", port)

        uscard.socket = RedirectedSocket
        return uscard.Reader().createConnection(), requested

    def tearDown(self):
        uscard.socket = socket

    def test_no_simulator_means_no_card(self):
        conn, requested = self.connection_to(closed_port())
        self.assertFalse(conn.isCardInserted())
        self.assertEqual(requested, [("127.0.0.1", 21111)])
        # SmartcardException is the common base class of all card errors
        for call in (
            lambda: conn.connect(uscard.CardConnection.T1_protocol),
            lambda: conn.transmit(b"\x00\xa4\x04\x00"),
        ):
            with self.assertRaises(uscard.SmartcardException) as cm:
                call()
            self.assertIsInstance(cm.exception, uscard.NoCardException)
            self.assertEqual(str(cm.exception), "no card inserted")

    def test_transmit_goes_through_the_simulator(self):
        port = _next_port[0]
        _next_port[0] += 1
        card = TCPHost(port)
        conn, _ = self.connection_to(port)
        conn.connect(uscard.CardConnection.T1_protocol)
        self.assertTrue(conn.isCardInserted())
        # a broken transmit must fail the test, not block it forever in recv
        conn.s.settimeout(2)
        wait(card.isconnected)
        # the response is queued first: transmit sends, then blocks in recv
        card.write(b"\x90\x00")
        apdu = b"\x00\xa4\x04\x00"
        self.assertEqual(conn.transmit(bytearray(apdu)), b"\x90\x00")
        wait(lambda: card.any() == len(apdu))
        self.assertEqual(card.read(), apdu)
