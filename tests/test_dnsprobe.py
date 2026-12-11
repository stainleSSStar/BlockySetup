#!/usr/bin/env python3
"""Testy sondy DNS: kompresja nazw (T22) i wymagania co do sekcji pytania i odpowiedzi (T23)."""
from pathlib import Path

import importlib.util
import socket
import struct
import tempfile
import threading
import unittest

spec = importlib.util.spec_from_file_location('dnsprobe', Path(__file__).resolve().parents[1] / 'scripts' / 'dnsprobe.py')
dnsprobe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dnsprobe)


# Kompletny rekord odpowiedzi: nazwa właściciela to wskaźnik do pytania, typ A, TTL i cztery
# bajty adresu. Sam nagłówek z ANCOUNT>1 nie jest odpowiedzią — rekord musi być w całości.
ANSWER = b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, 60, 4) + b'\x5d\xb8\xd7\x22'

# Stałe identyfikatory i nazwa używane w ręcznie budowanych pakietach.
IDENT = 0x1234
NAME = 'www.example.com'


def question(name=NAME):
    """Sekcja pytania: etykiety nazwy, zero i typ+klasa."""
    labels = b''.join(bytes([len(part)]) + part.encode() for part in name.split('.'))
    return labels + b'\x00' + struct.pack('!HH', 1, 1)


def header(qdcount=1, ancount=0, ident=IDENT, flags=0x8180):
    """Nagłówek odpowiedzi DNS."""
    return struct.pack('!HHHHHH', ident, flags, qdcount, ancount, 0, 0)


def pointer(offset):
    """Wskaźnik kompresji na wcześniejsze wystąpienie nazwy."""
    return struct.pack('!H', 0xC000 | offset)


def record(owner, rtype, rdata):
    """Rekord: nazwa właściciela, typ, klasa, TTL i dane."""
    return owner + struct.pack('!HHIH', rtype, 1, 60, len(rdata)) + rdata


class FakeResolver:
    """Serwer UDP na localhostu: odpowiada zgodnie z trybem albo milczy."""

    def __init__(self, mode='ok', family=socket.AF_INET):
        self.mode = mode
        self.family = family
        self.host = '127.0.0.1' if family == socket.AF_INET else '::1'
        self.sock = socket.socket(family, socket.SOCK_DGRAM)
        self.sock.bind((self.host, 0))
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
                'no-answer': (0x8180, 1),
                'foreign-question': (0x8180, 1),
            }.get(self.mode, (0x8180, 1))
            header_bytes = struct.pack('!HHHHHH', ident, flags, 1, ancount, 0, 0)
            question_bytes = data[12:]
            if self.mode == 'foreign-question':
                question_bytes = b'\x03www\x07example\x03com\x00' + struct.pack('!HH', 1, 1)
            packet = header_bytes + question_bytes
            if self.mode != 'no-answer':
                packet += ANSWER
            if self.mode == 'foreign-sender':
                # Odpowiedź z innego gniazda (inny port): to nie jest serwer, do którego
                # wysłaliśmy zapytanie.
                with socket.socket(self.family, socket.SOCK_DGRAM) as other:
                    other.bind((self.host, 0))
                    other.sendto(packet, addr)
                continue
            self.sock.sendto(packet, addr)

    def close(self):
        self.sock.close()


class DnsProbeTests(unittest.TestCase):
    def resolve(self, mode, **kwargs):
        server = FakeResolver(mode)
        self.addCleanup(server.close)
        return dnsprobe.resolve(server='127.0.0.1', port=server.port, timeout=1.0, **kwargs)

    def resolve_ipv6(self, mode='ok'):
        try:
            probe = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
        except OSError:
            self.skipTest('Brak IPv6 w tym środowisku')
        probe.close()
        server = FakeResolver(mode, socket.AF_INET6)
        self.addCleanup(server.close)
        return dnsprobe.resolve(server='::1', port=server.port, timeout=1.0)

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

    def test_answer_without_a_complete_record_is_rejected(self):
        # Nagłówek z ANCOUNT>0 sam w sobie nie jest odpowiedzią: bez kompletnego rekordu
        # w sekcji odpowiedzi nie ma czego liczyć.
        ok, detail = self.resolve('no-answer')
        self.assertFalse(ok)
        self.assertIn('kompletnego rekordu', detail)

    def test_response_for_another_question_is_rejected(self):
        # Odpowiedź na inne pytanie (inna nazwa) nie potwierdza, że Blocky rozwiązał
        # naszą nazwę.
        ok, detail = self.resolve('foreign-question')
        self.assertFalse(ok)
        self.assertIn('innego pytania', detail)

    def test_response_from_another_server_is_rejected(self):
        # Odpowiedź musi przyjść z adresu i portu, do którego wysłaliśmy zapytanie.
        ok, detail = self.resolve('foreign-sender')
        self.assertFalse(ok)
        self.assertIn('nie od', detail)

    def test_ipv6_listener_is_probed_over_ipv6(self):
        # Gniazdo zawsze AF_INET oznaczałoby, że konfiguracja z samym IPv6 zgłasza
        # „DNS nie działa" mimo działającego Blocky.
        ok, detail = self.resolve_ipv6()
        self.assertTrue(ok, detail)
        self.assertIn('example.com', detail)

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


class CompressionTests(unittest.TestCase):
    """T22: nazwa właściciela może składać się z etykiet i wskaźnika kompresji."""

    def parse(self, data, name=NAME):
        return dnsprobe.parse_response(data, IDENT, name)

    def test_partial_compression_is_parsed(self):
        # Właściciel rekordu: etykieta „cdn" plus wskaźnik na nazwę z pytania.
        owner = b'\x03cdn' + pointer(12)
        packet = header(1, 1) + question() + record(owner, 1, bytes([1, 2, 3, 4]))
        self.assertEqual(self.parse(packet), (0, 1))

    def test_partial_compression_with_several_records_is_counted(self):
        # Przy dwóch rekordach parser zaniżał licznik: pierwszy rekord (CNAME) wskazywał
        # na nazwę z pytania, drugi miał właściciela z częściową kompresją.
        target = b'\x03cdn\x07example\x03net\x00'
        cname = record(pointer(12), 5, target)
        owner = b'\x03cdn' + pointer(12 + len(question()) + len(cname))
        packet = header(1, 2) + question() + cname + record(owner, 1, bytes([1, 2, 3, 4]))
        self.assertEqual(self.parse(packet), (0, 1))

    def test_compression_pointer_alone_is_parsed(self):
        packet = header(1, 1) + question() + record(pointer(12), 1, bytes([1, 2, 3, 4]))
        self.assertEqual(self.parse(packet), (0, 1))

    def test_name_with_a_pointer_resolves_to_the_full_name(self):
        # Nazwa złożona z etykiety i wskaźnika rozwija się do pełnej nazwy.
        data = b'\x03www\x07example\x03com\x00' + b'\xc0\x00'
        name, offset = dnsprobe._read_name(data, 17)
        self.assertEqual(name, 'www.example.com')
        self.assertEqual(offset, 19)

    def test_truncated_compression_pointer_is_rejected(self):
        # Wskaźnik ucięty w połowie — pakiet jest niekompletny.
        owner = b'\x03cdn\xc0'
        packet = header(1, 1) + question() + owner
        with self.assertRaises(ValueError):
            self.parse(packet)

    def test_compression_pointer_outside_the_packet_is_rejected(self):
        owner = b'\x03cdn' + struct.pack('!H', 0xC000 | 4096)
        packet = header(1, 1) + question() + owner
        with self.assertRaises(ValueError):
            self.parse(packet)

    def test_forward_compression_pointer_is_rejected(self):
        # Wskaźnik do przodu jest nielegalny i zapętlałby parsowanie.
        owner = b'\x03cdn' + pointer(len(header(1, 1)) + len(question()) + 40)
        packet = header(1, 1) + question() + owner
        with self.assertRaises(ValueError):
            self.parse(packet)

    def test_truncated_label_is_rejected(self):
        # Etykieta deklaruje więcej bajtów, niż zostało w pakiecie.
        packet = header(1, 1) + question() + b'\x10abc'
        with self.assertRaises(ValueError):
            self.parse(packet)


class ResponseShapeTests(unittest.TestCase):
    """T23: odpowiedź musi mieć jedno pytanie i rekord typu zapytania."""

    def parse(self, data, name=NAME):
        return dnsprobe.parse_response(data, IDENT, name)

    def test_answer_record_of_the_query_type_is_accepted(self):
        packet = header(1, 1) + question() + record(pointer(12), 1, bytes([1, 2, 3, 4]))
        self.assertEqual(self.parse(packet), (0, 1))

    def test_cname_only_answer_is_rejected(self):
        # Sama CNAME nie potwierdza, że nazwa została rozwiązana na adres.
        target = b'\x03cdn\x07example\x03net\x00'
        packet = header(1, 1) + question() + record(pointer(12), 5, target)
        with self.assertRaises(ValueError) as caught:
            self.parse(packet)
        self.assertIn('nie zawiera rekordu typu', str(caught.exception))

    def test_cname_with_an_address_record_is_accepted(self):
        target = b'\x03cdn\x07example\x03net\x00'
        cname = record(pointer(12), 5, target)
        packet = header(1, 2) + question() + cname + record(pointer(12), 1, bytes([1, 2, 3, 4]))
        self.assertEqual(self.parse(packet), (0, 1))

    def test_zero_questions_are_rejected(self):
        packet = header(0, 1) + question() + record(pointer(12), 1, bytes([1, 2, 3, 4]))
        with self.assertRaises(ValueError) as caught:
            self.parse(packet)
        self.assertIn('zamiast jednego', str(caught.exception))

    def test_two_questions_are_rejected(self):
        packet = header(2, 1) + question() + record(pointer(12), 1, bytes([1, 2, 3, 4]))
        with self.assertRaises(ValueError) as caught:
            self.parse(packet)
        self.assertIn('zamiast jednego', str(caught.exception))

    def test_answer_without_a_record_of_the_query_type_fails_the_probe(self):
        # Pełna ścieżka sondy: odpowiedź z samą CNAME nie może przejść jako sukces.
        ok, detail = dnsprobe.resolve(server='127.0.0.1', port=1, timeout=0.2, name='a..b')
        self.assertFalse(ok)
        self.assertIn('nie nadaje się', detail)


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

    def test_ipv6_loopback_is_recognised(self):
        path = self.config('ports:\n  dns: "[::1]:53"\n')
        self.assertEqual(dnsprobe.listener_from_config(path), ('::1', 53))

    def test_ipv6_address_is_recognised(self):
        path = self.config('ports:\n  dns: "[fd00::5]:53"\n')
        self.assertEqual(dnsprobe.listener_from_config(path), ('fd00::5', 53))

    def test_host_name_is_recognised(self):
        path = self.config('ports:\n  dns: blocky.lan:53\n')
        self.assertEqual(dnsprobe.listener_from_config(path), ('blocky.lan', 53))

    def test_ipv6_listener_keeps_its_own_port(self):
        path = self.config('ports:\n  http: "[::1]:4000"\n')
        self.assertEqual(
            dnsprobe.listener_from_config(path, key='http', default=('127.0.0.1', 4000)),
            ('::1', 4000))


if __name__ == '__main__':
    unittest.main()
