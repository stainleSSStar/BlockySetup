#!/usr/bin/env python3
"""Funkcjonalna kontrola DNS: czy Blocky naprawdę rozwiązuje nazwę, a nie tylko odpowiada.

`blocky healthcheck` potwierdza jedynie, że lokalne zapytanie dostało odpowiedź — nie sprawdza
kodu odpowiedzi ani tego, czy nazwa zewnętrzna w ogóle się rozwiązuje. Ten moduł wysyła jedno
zapytanie A po UDP do adresu z ports.dns aktywnej konfiguracji (domyślnie 127.0.0.1:53) i wymaga
RCODE=0, zgodnego z zapytaniem pytania oraz co najmniej jednego kompletnego rekordu w sekcji
odpowiedzi. Używa go `update.py` (przed i po wymianie kontenera Blocky).

Rekord w sekcji odpowiedzi musi dotyczyć nazwy z pytania (albo nazwy, do której prowadzi
łańcuch CNAME zaczynający się w pytaniu) — rekord obcej nazwy wygląda jak odpowiedź,
ale rozwiązuje coś zupełnie innego.

Adres nasłuchu może być IPv4, IPv6 albo nazwą hosta: rodzinę adresów wybieramy z
`socket.getaddrinfo`, a odpowiedź musi przyjść z tego samego adresu i portu, do którego
wysłaliśmy zapytanie — inaczej odpowiedziałby inny serwer.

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
# Adresy, do których host zawsze dociera sam do siebie.
LOOPBACK = ('127.0.0.1', '::1')
# Najdłuższa nazwa DNS ma 255 bajtów — rozwinięcie wskaźników kompresji nie może
# przekroczyć tej granicy.
MAX_NAME_LENGTH = 255
# Każdy przeskok wskaźnika kompresji to jedno zejście rekurencji. Legalna nazwa ma
# najwyżej 127 etykiet (255 bajtów), więc łańcuch dłuższy niż 255 przeskoków jest
# uszkodzony albo złośliwy — bez limitu kończył się RecursionError.
MAX_POINTER_HOPS = 255
# Długość danych rekordu adresu: A ma cztery bajty, AAAA szesnaście.
ADDRESS_RDLENGTH = {1: 4, 28: 16}
# Typ rekordu CNAME: wskazuje nazwę, pod którą leży właściwa odpowiedź.
CNAME_TYPE = 5


class MalformedPointer(ValueError):
    """Wskaźnik kompresji wskazuje poza pakiet, do przodu albo na siebie.

    Osobny typ, bo taki wskaźnik unieważnia odpowiedź w całości. To nie jest
    „rekord, którego brakuje" (urwany odcinek), tylko obca albo uszkodzona
    nazwa — dlatego taki błąd nie może zostać zjedzony jako koniec sekcji.
    """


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


def _read_name(data, offset, visited=None, hops=0):
    """(nazwa z kropkami, offset za nazwą) albo ValueError dla urwanej nazwy.

    Nazwa może składać się z etykiet i wskaźnika kompresji (`\x03cdn` + wskaźnik
    to jedno imię). Wskaźnik musi wskazywać wcześniejszego wystąpienia nazwy,
    więc nigdy nie zapętlimy parsowania — wskaźnik może jednak wskazać sam
    siebie albo zamknąć cykl, dlatego pilnujemy odwiedzonych offsetów w obrębie
    jednej nazwy i długości rozwinięcia.
    Liczbę przeskoków ogranicza MAX_POINTER_HOPS: dłuższy łańcuch kończy się
    ValueError, a nie RecursionError.
    """
    if hops >= MAX_POINTER_HOPS:
        raise ValueError('zbyt głęboki łańcuch wskaźników kompresji')
    if visited is None:
        visited = set()
    if offset in visited:
        # Ten sam offset drugi raz w jednym rozwinięciu: wskaźnik wskazuje siebie
        # albo tworzy cykl. Bez tego parsowanie skończyłoby się RecursionError.
        raise MalformedPointer('cykl wskaźników kompresji')
    visited.add(offset)
    labels = []
    expanded = 0
    while True:
        if offset >= len(data):
            raise ValueError('nazwa urwana')
        length = data[offset]
        offset += 1
        if length == 0:
            break
        if length & 0xC0 == 0xC0:
            # Wskaźnik kompresji kończy nazwę; dalej jest nazwa, na którą wskazuje.
            if offset + 1 > len(data):
                raise ValueError('wskaźnik urwany')
            target = ((length & 0x3F) << 8) | data[offset]
            if target >= len(data):
                raise MalformedPointer('wskaźnik kompresji poza pakietem')
            if target == offset - 1:
                # Wskaźnik na własny pierwszy bajt: nazwa wskazuje samą siebie.
                raise MalformedPointer('wskaźnik kompresji wskazuje siebie')
            if target >= offset - 1:
                # Wskaźnik musi wskazywać wcześniejszego wystąpienia nazwy,
                # inaczej parsowanie zapętliłoby się na siebie.
                raise MalformedPointer('wskaźnik kompresji wskazuje do przodu')
            pointed, _ = _read_name(data, target, visited, hops + 1)
            if pointed:
                labels.append(pointed)
                expanded += len(pointed) + 1
            offset += 1  # za drugi bajt wskaźnika
            break
        if length & 0xC0:
            raise ValueError('etykieta nieznanego typu')
        if length > 63 or offset + length > len(data):
            raise ValueError('etykieta urwana')
        labels.append(data[offset:offset + length].decode('ascii', errors='replace'))
        expanded += length + 1
        offset += length
    if expanded > MAX_NAME_LENGTH:
        raise ValueError('rozwinięta nazwa jest za długa')
    return '.'.join(labels).lower(), offset


def cname_target(data, rdata, rdlength):
    """Nazwa wskazywana przez rekord CNAME albo None, gdy rdata jest uszkodzone.

    Rdata CNAME to dokładnie jedna nazwa: jej długość w bajtach musi się zgadzać
    z `rdlength`. Pusta rdata, za długa albo za krótka oznacza rekord, którego celu
    nie znamy — taki CNAME nie może wydłużyć łańcucha aliasów.

    Wskaźnik kompresji wskazujący poza pakiet albo do przodu unieważnia całą
    odpowiedź (MalformedPointer), więc nie wolno go zignorować.
    """
    if rdlength < 1:
        return None
    try:
        target, end = _read_name(data, rdata)
    except MalformedPointer:
        # Uszkodzony wskaźnik unieważnia odpowiedź w całości — także w łańcuchu aliasów.
        raise
    except ValueError:
        # Nazwa urwana albo za długa: rekord nie opisuje aliasu.
        return None
    if end != rdata + rdlength:
        # Nazwa nie wypełnia rdata: w rekordzie są śmieci albo nazwa wykracza poza niego.
        return None
    return target or None


def parse_response(data, ident, name=None, qtype=1, qclass=1):
    """Zwraca (rcode, liczba kompletnych rekordów odpowiedzi) albo rzuca ValueError dla obcej odpowiedzi.

    Nagłówek z ANCOUNT>0 sam w sobie nie jest odpowiedzią: sprawdzamy, że sekcja pytania
    odpowiada naszemu zapytaniu oraz że w sekcji odpowiedzi leży kompletny rekord typu
    zapytania. Sama CNAME nie potwierdza rozwiązania nazwy na adres.

    Właściciel rekordu musi być powiązany z nazwą z pytania — inaczej rekord adresu
    obcej nazwy wyglądałby jak odpowiedź na nasze pytanie. Powiązane są: nazwa
    z pytania oraz nazwy, do których prowadzą rekordy CNAME zaczynające się
    w pytaniu (prawdziwy łańcuch CNAME). Wskaźniki kompresji muszą wskazywać
    wcześniejsze wystąpienie nazwy wewnątrz pakietu — wskaźnik poza pakietem,
    do przodu albo na siebie unieważnia całą odpowiedź.

    Rekord CNAME musi mieć klasę zapytania, a jego rdata musi zawierać dokładnie
    jedną nazwę (długość nazwy w bajtach = `rdlength`). Uszkodzony CNAME nie wydłuża
    łańcucha aliasów, więc rekord adresu leżący pod jego celem jest traktowany jak
    rekord obcej nazwy.
    """
    if len(data) < 12:
        raise ValueError('odpowiedź krótsza niż nagłówek DNS')
    reply_id, flags, qdcount, ancount, _, _ = struct.unpack('!HHHHHH', data[:12])
    if reply_id != ident:
        raise ValueError('odpowiedź ma inny identyfikator niż zapytanie')
    if not flags & 0x8000:
        raise ValueError('pakiet nie jest odpowiedzią (brak bitu QR)')
    if qdcount != 1:
        # Jedno pytanie, jedna odpowiedź: brak sekcji pytania albo ich nadmiar oznacza
        # odpowiedź, której nie da się powiązać z naszym zapytaniem.
        raise ValueError(f'odpowiedź deklaruje {qdcount} pytań zamiast jednego')
    offset = 12
    try:
        question, offset = _read_name(data, offset)
    except ValueError as error:
        raise ValueError(f'odpowiedź ma uszkodzoną sekcję pytania ({error})')
    if len(data) < offset + 4:
        raise ValueError('odpowiedź ma niepełną sekcję pytania')
    found_type, found_class = struct.unpack('!HH', data[offset:offset + 4])
    offset += 4
    if name is not None and question != name.strip('.').lower():
        raise ValueError(f'odpowiedź dotyczy innego pytania ({question})')
    if found_type != qtype:
        raise ValueError(f'odpowiedź ma inny typ zapytania ({found_type})')
    if found_class != qclass:
        raise ValueError(f'odpowiedź ma inną klasę zapytania ({found_class})')
    answers = 0
    complete = 0
    malformed = 0
    broken_cnames = 0
    foreign = 0
    records = []
    for _ in range(ancount):
        try:
            # Nazwa właściciela rekordu: rozwijamy ją, bo porównujemy ją z nazwą
            # z pytania. `_read_name` waliduje przy okazji wskaźniki kompresji.
            owner, offset = _read_name(data, offset)
        except MalformedPointer:
            # Wskaźnik poza pakietem, do przodu albo na siebie unieważnia całą
            # sekcję odpowiedzi — nie wolno go zignorować i policzyć reszty.
            raise
        except ValueError:
            # Urwany rekord: kończymy sekcję, brakującego rekordu i tak nie policzymy.
            break
        if len(data) < offset + 10:
            break
        rtype, rclass, _, rdlength = struct.unpack('!HHIH', data[offset:offset + 10])
        rdata = offset + 10
        offset = rdata + rdlength
        if len(data) < offset:
            break
        complete += 1
        records.append((owner, rtype, rclass, rdata, rdlength))
    # Nazwy, pod którymi odpowiedź na nasze pytanie może leżeć: sama nazwa
    # z pytania oraz cele łańcucha CNAME, który zaczyna się w pytaniu.
    aliases = {question}
    changed = True
    while changed:
        changed = False
        for owner, rtype, rclass, rdata, rdlength in records:
            if rtype != CNAME_TYPE or owner not in aliases:
                continue
            if rclass != qclass:
                # CNAME obcej klasy (np. CH) nie opisuje aliasu w klasie zapytania.
                broken_cnames += 1
                continue
            target = cname_target(data, rdata, rdlength)
            if target is None:
                broken_cnames += 1
                continue
            if target not in aliases:
                aliases.add(target)
                changed = True
    for owner, rtype, rclass, _, rdlength in records:
        # Liczymy tylko rekordy typu zapytania: sama CNAME nie potwierdza,
        # że nazwa została rozwiązana na adres. Rekord adresu musi mieć klasę
        # zapytania i dane o właściwej długości (A: cztery bajty, AAAA: szesnaście) —
        # pusty rekord albo rekord obcej klasy nie jest adresem.
        if rtype != qtype:
            continue
        expected = ADDRESS_RDLENGTH.get(qtype)
        if rclass != qclass or (expected is not None and rdlength != expected):
            malformed += 1
            continue
        if owner not in aliases:
            # Rekord dotyczy obcej nazwy: odpowiedź na niego nie potwierdza,
            # że Blocky rozwiązał nazwę z pytania.
            foreign += 1
            continue
        answers += 1
    if ancount and not complete:
        raise ValueError('odpowiedź deklaruje rekordy, ale nie zawiera kompletnego rekordu odpowiedzi')
    if complete and not answers:
        detail = 'tylko rekordy innych typów'
        if foreign:
            detail = f'{foreign} rekord(ów) typu {qtype} dotyczy obcej nazwy'
        elif malformed:
            detail = (f'{malformed} rekord(ów) typu {qtype} z błędną klasą '
                      f'lub długością danych')
        elif broken_cnames:
            detail = f'{broken_cnames} rekord(ów) CNAME z uszkodzonym celem'
        raise ValueError(f'odpowiedź nie zawiera rekordu typu {qtype} ({detail})')
    return flags & 0x000F, answers


def listener_from_config(path=DEFAULT_CONFIG, key='dns', default=None):
    """
    `key` wybiera wpis `ports.*` (domyślnie `dns`), a `default` zastępuje domyślny loopback:53.(host, port) z `ports.dns` aktywnej konfiguracji; domyślny loopback, gdy nie da się odczytać.

    Blocky może nasłuchiwać na adresie innym niż 127.0.0.1 (np. 192.168.1.5:53). Sondowanie na
    sztywno loopbacku dawałoby wtedy fałszywy alarm po każdej aktualizacji i wyłączało wykrywanie
    regresji DNS.

    Adres może być IPv4, IPv6 w nawiasach (`[::1]:53`, `[fd00::5]:53`) albo nazwą hosta —
    w każdym przypadku zwracamy adres w postaci surowej (bez nawiasów), a rodzinę adresów
    ustalamy dopiero przy sondowaniu (`socket.getaddrinfo`).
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
        # IPv6: zwykły fallback to 127.0.0.1, a przy nasłuchu wyłącznie na IPv6 nie ma do czego
        # się cofnąć — zwracamy wtedy adres pętli zwrotnej IPv6.
        if host in ('::1', '::'):
            return ('::1' if host == '::' else host), port
    for host, port in candidates:
        if re.fullmatch(r'\d+\.\d+\.\d+\.\d+', host):
            return host, port
    for host, port in candidates:
        # Adres IPv6 bez nawiasów albo nazwa hosta: rozstrzygnie je getaddrinfo.
        if host:
            return host, port
    return fallback


def endpoint_candidates(server, port):
    """(rodzina adresów, adres) dla każdego wariantu nazwy albo adresu serwera."""
    try:
        infos = socket.getaddrinfo(server, port, type=socket.SOCK_DGRAM)
    except socket.gaierror:
        return []
    candidates = []
    for family, _, _, _, address in infos:
        item = (family, address)
        if item not in candidates:
            candidates.append(item)
    return candidates


def same_endpoint(left, right):
    """Czy dwa adresy socketów wskazują ten sam host i port."""
    return tuple(left[:2]) == tuple(right[:2])


def resolve(name=DEFAULT_NAME, server=None, port=None, timeout=DEFAULT_TIMEOUT):
    """Zwraca (True, opis) tylko dla RCODE=0 z co najmniej jednym kompletnym rekordem odpowiedzi."""
    if server is None or port is None:
        default_server, default_port = listener_from_config()
        server = default_server if server is None else server
        port = default_port if port is None else port
    try:
        ident, query = build_query(name)
    except (UnicodeError, ValueError) as error:
        return False, f'nazwa {name!r} nie nadaje się na zapytanie DNS ({error})'
    candidates = endpoint_candidates(server, port)
    if not candidates:
        return False, f'nie udało się rozwiązać adresu {server} (port {port})'
    failure = None
    for family, address in candidates:
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout)
                sock.sendto(query, address)
                data, sender = sock.recvfrom(4096)
        except socket.timeout:
            failure = f'brak odpowiedzi z {server}:{port} w ciągu {timeout:g} s'
            continue
        except OSError as error:
            failure = f'nie udało się wysłać zapytania do {server}:{port} ({error.strerror or error})'
            continue
        if not same_endpoint(sender, address):
            return False, (f'odpowiedź przyszła od {sender[0]}:{sender[1]}, a nie od '
                           f'{address[0]}:{address[1]}')
        try:
            rcode, answers = parse_response(data, ident, name)
        except ValueError as error:
            return False, str(error)
        if rcode != 0:
            return False, f'{RCODES.get(rcode, f"RCODE {rcode}")} dla {name}'
        if answers == 0:
            return False, f'odpowiedź bez rekordów dla {name}'
        return True, f'{name}: {answers} rekord(ów) w odpowiedzi'
    return False, failure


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
