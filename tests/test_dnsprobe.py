import importlib.util
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest

spec = importlib.util.spec_from_file_location('dnsprobe', Path(__file__).resolve().parents[1] / 'scripts' / 'dnsprobe.py')
dnsprobe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dnsprobe)


class FakeResolver:
    """Serwer UDP na localhostu: odpowiada zgodnie z trybem albo milczy."""

    def __init__(self, mode='ok'):
        self.mode = mode
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                return
            ident = struct.unpack('!H', data[:2])[0]
            if self.mode == 'silent':
                continue
            if self.mode == 'wrong-id':
                ident = (ident + 1) & 0xFFFF
            if self.mode == 'short':
                self.sock.sendto(b'\x00\x01', addr)
                continue
            flags, ancount = {
                'query': (0x0100, 0),
                'servfail': (0x8182, 0),
                'empty': (0x8180, 0),
            }.get(self.mode, (0x8180, 1))
            header = struct.pack('!HHHHHH', ident, flags, 1, ancount, 0, 0)
            self.sock.sendto(header + data[12:], addr)

    def close(self):
        self.sock.close()


class DnsProbeTests(unittest.TestCase):
    def resolve(self, mode, **kwargs):
        server = FakeResolver(mode)
        self.addCleanup(server.close)
        return dnsprobe.resolve(server='127.0.0.1', port=server.port, timeout=1.0, **kwargs)

    def test_query_layout(self):
        ident, packet = dnsprobe.build_query('example.com', ident=0x1234)
        self.assertEqual(ident, 0x1234)
        self.assertEqual(packet[:12], struct.pack('!HHHHHH', 0x1234, 0x0100, 1, 0, 0, 0))
        self.assertEqual(packet[12:], b'\x07example\x03com\x00' + struct.pack('!HH', 1, 1))

    def test_answer_with_records_is_a_success(self):
        ok, detail = self.resolve('ok')
        self.assertTrue(ok, detail)
        self.assertIn('example.com', detail)

    def test_missing_answer_is_a_timeout(self):
        ok, detail = self.resolve('silent')
        self.assertFalse(ok)
        self.assertIn('brak odpowiedzi', detail)

    def test_servfail_is_a_failure(self):
        # Samo „port odpowiada" nie wystarczy: SERVFAIL oznacza, że upstreamy nie działają.
        ok, detail = self.resolve('servfail')
        self.assertFalse(ok)
        self.assertIn('SERVFAIL', detail)

    def test_empty_answer_section_is_a_failure(self):
        ok, detail = self.resolve('empty')
        self.assertFalse(ok)
        self.assertIn('bez rekordów', detail)

    def test_foreign_identifier_is_rejected(self):
        ok, detail = self.resolve('wrong-id')
        self.assertFalse(ok)
        self.assertIn('identyfikator', detail)

    def test_packet_without_the_response_bit_is_rejected(self):
        ok, detail = self.resolve('query')
        self.assertFalse(ok)
        self.assertIn('QR', detail)

    def test_short_packet_is_rejected(self):
        ok, detail = self.resolve('short')
        self.assertFalse(ok)
        self.assertIn('nagłówek', detail)

    def test_invalid_name_is_reported_without_a_socket(self):
        ok, detail = dnsprobe.resolve(name='a..b')
        self.assertFalse(ok)
        self.assertIn('nie nadaje się', detail)

    def test_usage_error(self):
        self.assertEqual(dnsprobe.main(['a', 'b']), 2)


class ListenerTests(unittest.TestCase):
    """listener_from_config: adres z ports.* zamiast sztywnego loopbacku."""

    def config(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'config.yml'
        path.write_text(text)
        return path

    def test_lan_address_is_used(self):
        path = self.config('ports:\n  dns: 192.168.1.5:53\n')
        self.assertEqual(dnsprobe.listener_from_config(path), ('192.168.1.5', 53))

    def test_all_interfaces_fall_back_to_loopback(self):
        path = self.config('ports:\n  dns: 0.0.0.0:53\n')
        self.assertEqual(dnsprobe.listener_from_config(path), ('127.0.0.1', 53))

    def test_other_entry_and_default(self):
        path = self.config('ports:\n  http: 192.168.1.5:4000\n')
        self.assertEqual(
            dnsprobe.listener_from_config(path, key='http', default=('127.0.0.1', 4000)),
            ('192.168.1.5', 4000))

    def test_missing_file_uses_the_default(self):
        missing = Path('/nie-ma-mnie.yml')
        self.assertEqual(dnsprobe.listener_from_config(missing), ('127.0.0.1', 53))
        self.assertEqual(
            dnsprobe.listener_from_config(missing, key='http', default=('127.0.0.1', 4000)),
            ('127.0.0.1', 4000))


if __name__ == '__main__':
    unittest.main()
