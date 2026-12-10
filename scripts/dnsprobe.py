#!/usr/bin/env python3
"""Funkcjonalna kontrola DNS: czy Blocky naprawdę rozwiązuje nazwę, a nie tylko odpowiada.

`blocky healthcheck` potwierdza jedynie, że lokalne zapytanie dostało odpowiedź — nie sprawdza
kodu odpowiedzi ani tego, czy nazwa zewnętrzna w ogóle się rozwiązuje. Ten moduł wysyła jedno
zapytanie A po UDP do adresu z ports.dns aktywnej konfiguracji (domyślnie 127.0.0.1:53) i wymaga RCODE=0 oraz co najmniej jednego rekordu w sekcji
odpowiedzi. Używa go `update.py` (przed i po wymianie kontenera Blocky).

Kontrola celowo nie sprawdza list blokujących: przy `blocking.loading.strategy: fast` listy
dociągają się w tle, więc odpowiedź dla zablokowanej domeny zależy od chwili zapytania.
"""
import random
import re
import socket
import struct
import sys
from pathlib import Path

DEFAULT_NAME = 'example.com'
DEFAULT_SERVER = '127.0.0.1'
DEFAULT_PORT = 53
DEFAULT_TIMEOUT = 5.0
DEFAULT_CONFIG = '/opt/blocky/config.yml'
RCODES = {0: 'NOERROR', 1: 'FORMERR', 2: 'SERVFAIL', 3: 'NXDOMAIN', 4: 'NOTIMP', 5: 'REFUSED'}


def build_query(name, ident=None, qtype=1, qclass=1):
    """Zwraca (identyfikator, pakiet zapytania) dla jednej nazwy z ustawionym bitem RD."""
    ident = random.randrange(0, 65536) if ident is None else ident
    labels = b''
    for label in name.strip('.').split('.'):
        encoded = label.encode('ascii')
        if not 1 <= len(encoded) <= 63:
            raise ValueError(f'etykieta „{label}" ma niedozwoloną długość')
        labels += bytes([len(encoded)]) + encoded
    if not labels:
        raise ValueError('pusta nazwa')
    header = struct.pack('!HHHHHH', ident, 0x0100, 1, 0, 0, 0)
    return ident, header + labels + b'\x00' + struct.pack('!HH', qtype, qclass)


def parse_response(data, ident):
    """Zwraca (rcode, liczba rekordów odpowiedzi) albo rzuca ValueError dla obcej odpowiedzi."""
    if len(data) < 12:
        raise ValueError('odpowiedź krótsza niż nagłówek DNS')
    reply_id, flags, _, ancount, _, _ = struct.unpack('!HHHHHH', data[:12])
    if reply_id != ident:
        raise ValueError('odpowiedź ma inny identyfikator niż zapytanie')
    if not flags & 0x8000:
        raise ValueError('pakiet nie jest odpowiedzią (brak bitu QR)')
    return flags & 0x000F, ancount


def listener_from_config(path=DEFAULT_CONFIG, key='dns', default=None):
    """
    `key` wybiera wpis `ports.*` (domyślnie `dns`), a `default` zastępuje domyślny loopback:53.(host, port) z `ports.dns` aktywnej konfiguracji; domyślny loopback, gdy nie da się odczytać.

    Blocky może nasłuchiwać na adresie innym niż 127.0.0.1 (np. 192.168.1.5:53). Sondowanie na
    sztywno loopbacku dawałoby wtedy fałszywy alarm po każdej aktualizacji i wyłączało wykrywanie
    regresji DNS.
    """
    fallback = (DEFAULT_SERVER, DEFAULT_PORT) if default is None else tuple(default)
    try:
        import yaml
    except ImportError:
        return fallback
    try:
        config = yaml.safe_load(Path(path).read_text()) or {}
        entries = (config.get('ports') or {}).get(key)
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        return fallback
    candidates = []
    for item in (entries if isinstance(entries, list) else [entries]):
        text = str(item).strip()
        match = re.fullmatch(r"(?:\[[^\]]+\]|[^:]*):(\d+)", text)
        if match:
            candidates.append((text.rsplit(':', 1)[0].strip('[]'), int(match.group(1))))
        elif text.isdigit():
            candidates.append(('', int(text)))
    # Loopback i wszystkie interfejsy są zawsze osiągalne z hosta; adres LAN wybieramy dopiero,
    # gdy nie ma bezpieczniejszego kandydata.
    for host, port in candidates:
        if host in ('', '0.0.0.0', '127.0.0.1', 'localhost'):
            return fallback[0], port
    for host, port in candidates:
        if re.fullmatch(r'\d+\.\d+\.\d+\.\d+', host):
            return host, port
    return fallback


def resolve(name=DEFAULT_NAME, server=None, port=None, timeout=DEFAULT_TIMEOUT):
    """Zwraca (True, opis) tylko dla RCODE=0 z co najmniej jednym rekordem odpowiedzi."""
    if server is None or port is None:
        default_server, default_port = listener_from_config()
        server = default_server if server is None else server
        port = default_port if port is None else port
    try:
        ident, query = build_query(name)
    except (UnicodeError, ValueError) as error:
        return False, f'nazwa {name!r} nie nadaje się na zapytanie DNS ({error})'
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            sock.sendto(query, (server, port))
            data, _ = sock.recvfrom(4096)
    except socket.timeout:
        return False, f'brak odpowiedzi z {server}:{port} w ciągu {timeout:g} s'
    except OSError as error:
        return False, f'nie udało się wysłać zapytania do {server}:{port} ({error.strerror or error})'
    try:
        rcode, ancount = parse_response(data, ident)
    except ValueError as error:
        return False, str(error)
    if rcode != 0:
        return False, f'{RCODES.get(rcode, f"RCODE {rcode}")} dla {name}'
    if ancount == 0:
        return False, f'odpowiedź bez rekordów dla {name}'
    return True, f'{name}: {ancount} rekord(ów) w odpowiedzi'


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) > 1 or (argv and argv[0] in ('-h', '--help')):
        print('Użycie: python3 scripts/dnsprobe.py [NAZWA]', file=sys.stderr)
        return 2
    ok, detail = resolve(argv[0] if argv else DEFAULT_NAME)
    print(('DNS działa: ' if ok else 'DNS nie działa: ') + detail,
          file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
