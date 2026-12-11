# BlockySetup — DNS i monitoring na DietPi

Konfiguracja Blocky v0.38.0 dla Raspberry Pi 5 / 64-bitowego DietPi.
Instalator uruchamia cztery kontenery Docker: Blocky, Prometheus, Grafana OSS i MariaDB.
Grafana automatycznie dostaje źródła danych oraz panele **Blocky — statystyki** i **Blocky — historia DNS**.

## Instalacja od zera

W konsoli SSH jako root:

```bash
apt-get update
apt-get install -y git ca-certificates
git clone https://github.com/stainleSSStar/BlockySetup.git /root/BlockySetup
cd /root/BlockySetup
bash install.sh
```

Jeśli Docker nie jest zainstalowany, skrypt instaluje go przez `dietpi-software install 162`.
Nie wykonuje aktualizacji systemu ani `apt upgrade`.
Poza DietPi zainstaluj najpierw Docker Engine. Instalator wymaga systemd, apt, Pythona 3 z PyYAML, `curl` i `ss`
(pakiet `iproute2`); brakujące pakiety doinstaluje sam. Bez `ss` kontrole portów nie działają, więc instalator
przerywa pracę zamiast je po cichu pomijać.

Flagi instalatora:

| Flaga | Działanie |
|---|---|
| `--monitoring-only` | dodaje monitoring do istniejącego kontenera Blocky; nadal odtwarza kontener bazy i utwardza konfigurację Blocky — to nie jest tryb „tylko do odczytu” |
| `--bind-api-local` | wiąże API HTTP Blocky z `127.0.0.1` (domyślnie **zachowuje obecne ustawienie**) |
| `--with-watchdog` | instaluje i włącza timer systemd pilnujący kontenerów |
| `--with-update-timer` | instaluje i włącza cotygodniowe sprawdzanie dostępnych aktualizacji |
| `--units-only` | instaluje wyłącznie jednostki systemd i kończy pracę — bez odtwarzania kontenerów, bez zmian w konfiguracji i bez kontroli zegara |
| `--recover-data` | zezwala na automatyczne odtworzenie kontenera `blocky-db` z zachowanego kontenera `NAZWA-before-DATA` na osieroconym wolumenie; bez tej flagi instalator odmawia (starszy obraz na zmigrowanym wolumenie) |
| `--allow-no-dns` | pozwala zakończyć instalację, gdy końcowa sonda DNS zawiedzie na świeżej instalacji; domyślnie skrypt wycofuje konfigurację i kończy się błędem |
| `-h`, `--help` | wypisuje użycie i kończy pracę bez żadnych zmian; nieznana flaga kończy pracę błędem zamiast uruchamiać instalację |

Na działającym serwerze watchdog włączysz bez przerywania usług:
`bash install.sh --units-only --with-watchdog`. Pełny `install.sh --with-watchdog` odtwarza
przy okazji kontenery monitoringu na ich dotychczasowych wolumenach i obrazach.

Instalator sprawdza własność repozytorium **w każdym trybie** (`--units-only`,
`--monitoring-only` i pełna instalacja) i robi to **przed pierwszą zmianą na hoście**:
katalog repozytorium, katalogi `scripts/` i `systemd/`, `update.sh` i wszystkie skrypty
wykonywane jako root muszą należeć do roota i nie mogą być zapisywalne dla grupy ani innych
użytkowników, a `update.sh` musi mieć bit wykonania (timer uruchamia go przez `exec`).
Kontrola nie zależy od tego, czy dodajesz timery: przy obcym właścicielu instalator kończy
pracę błędem, zanim cokolwiek zmieni na hoście.
Świeża instalacja wymaga też działającej sondy DNS po starcie Blocky: bez niej skrypt
wycofuje konfigurację i kończy się błędem, chyba że podasz `--allow-no-dns`.

## Dodanie monitoringu do istniejącego Blocky

```bash
git clone https://github.com/stainleSSStar/BlockySetup.git /root/BlockySetup
cd /root/BlockySetup
bash install.sh --monitoring-only
```

Jeśli checkout już istnieje, zamiast klonowania wykonaj `cd /root/BlockySetup && git pull --ff-only`.

Instalator wymaga kontenera `blocky` z obrazem `ghcr.io/0xerr0r/blocky` lub `spx01/blocky`,
z `--network host`, pliku `/opt/blocky/config.yml` zamontowanego jako `/app/config.yml`
i wolumenu `blocky_cache` w `/app/cache`. Porty DNS i HTTP w konfiguracji muszą wynosić 53 i 4000.

Zachowuje upstreamy, listy i grupy klientów. Włącza eksport metryk oraz historię do MariaDB,
ustawia cache na `/app/cache/lists`, a przed zmianą zapisuje kopię `/opt/blocky/config.yml.backup-*`.
Istniejącą sekcję `queryLog` **uzupełnia**: nadpisuje `type` i `target` (hasło bazy), a brakujące
klucze dodaje wartościami domyślnymi — nie dopisuje drugiej sekcji, bo powtórzony klucz YAML jest
odrzucany. Własne ustawienia (`logRetentionDays`, `flushInterval`, `ignore`) zostają.
Konfigurację waliduje obraz Blocky, który będzie jej używał, i czeka na `blocky healthcheck`.
Healthcheck potwierdza tylko, że lokalne zapytanie TCP dostało odpowiedź — **nie sprawdza kodu
odpowiedzi DNS ani rozwiązywania nazw zewnętrznych**. Funkcjonalną sondę DNS
(`scripts/dnsprobe.py`: RCODE=0 i co najmniej jeden rekord w odpowiedzi) wykonuje `update.sh`
przed i po wymianie kontenera Blocky. Przy nieudanym starcie instalator przywraca poprzednią
konfigurację.

Kontenery monitoringu o nazwach `blocky-db`, `blocky-prometheus` i `blocky-grafana` są odtwarzane
z zachowaniem ich wolumenów i istniejących obrazów. Dotychczasowe hasło Grafany pozostaje aktywne.
Skrypt sprawdza obrazy, wolumeny oraz hasło bazy przed zastąpieniem istniejących kontenerów.
Nie usuwa wolumenów. Nie nadpisuje pliku `mariadb.env` z wcześniejszej instrukcji.

Stare kontenery nie są usuwane, tylko zachowywane pod nazwą `NAZWA-before-DATA` z wyłączonym
autostartem. Dzięki temu przerwany przebieg (np. zanik prądu w połowie instalacji) nie zostawia
osieroconego wolumenu bazy. Kolejne uruchomienie odtwarza kontener `blocky-db` **na tym samym
wolumenie**, jeśli najnowszy zachowany kontener potwierdza hasło z `mariadb.env`; obraz bierze
z zachowanego kontenera, więc instalator nie podnosi wersji silnika bazy na istniejących danych.
Gdy hasło się nie zgadza albo nie ma zachowanego kontenera, instalator przerywa pracę bez zmian —
postępowanie opisuje sekcja „Wolumen bazy bez kontenera”.

Aktualizator obrazów (`update.sh`) **nie wdraża** plików monitoringu. Porównuje
`/opt/blocky/monitoring` z repo i ostrzega, gdy się różnią (np. po zmianie dashboardu albo źródła
danych w repo) — wdrożenie to `bash install.sh --monitoring-only`.

Cel zadania `blocky` w `prometheus.yml` instalator renderuje z `ports.http` aktywnej konfiguracji.
Sztywne `127.0.0.1:4000` z repo gubiłoby metryki przy `ports.http: 192.168.x.x:4000`: Prometheus
zbierałby z adresu, na którym Blocky nie nasłuchuje, a statystyki zniknęłyby bez żadnego błędu.
Gdy adres zmienisz później ręcznie, `update.sh` wypisze ostrzeżenie o rozjazdzie.

## Utwardzenie konfiguracji (odporne na zanik prądu)

| Ustawienie | Dlaczego |
|---|---|
| `blocking.loading.strategy: fast` | Przy `failOnError` Blocky, któremu po restarcie nie uda się pobrać żadnego źródła w grupie list, **kończy proces błędem** (`Error: can't start server`) i nie otwiera portu 53 — przy `--restart=unless-stopped` Docker podnosi kontener w pętli, więc cała sieć traci DNS do czasu powrotu łączności. Pojedyncze niedostępne źródło przy działającym drugim w tej samej grupie jest tylko logowane, a start przechodzi. Przy `fast` DNS odpowiada od razu, a listy ładują się w tle z cache na dysku. Zachowanie zmierzone na v0.38.0. |
| `pprof.enable: false` | Profiler Go pod `/debug` jest domyślnie włączony i byłby wystawiony na port HTTP. Wymaga Blocky ≥ v0.36 — starszy obraz odrzuca ten klucz. |
| `ports.http: 127.0.0.1:4000` | REST API Blocky nie ma autoryzacji: każdy host w LAN mógł wyłączyć blokowanie (`/api/blocking/disable`) albo wyczyścić cache. Prometheus i healthcheck używają `127.0.0.1`, więc działają dalej. **Domyślnie skrypty nie zmieniają tego ustawienia na istniejącym serwerze** — trzeba jawnie podać `--bind-api-local`. Nowa instalacja dostaje loopback z szablonu `config.yml`. |

Aby związać API z loopbackem na istniejącym serwerze, użyj `bash install.sh --bind-api-local`
lub `bash migrate.sh --apply --bind-api-local`. Aby wrócić do dostępu z LAN, ustaw w aktywnej
konfiguracji `ports.http: 4000`. Healthcheck obrazu sprawdza wyłącznie port DNS, więc zmiana
powiązania API nie wpływa na gotowość kontenera.

Na istniejącym serwerze pierwsze uruchomienie `install.sh` albo `migrate.sh --apply` przełącza
`blocking.loading.strategy` na `fast` **bez pytania**. Skutek: po restarcie DNS odpowiada od razu,
a listy dociągają się w tle — przez chwilę (zwykle kilkanaście–kilkadziesiąt sekund) zapytania
mogą przechodzić bez blokowania. Okno bez blokowania pojawia się tylko przy pustym cache: listy
startują z dysku (`cachePath` w wolumenie `blocky_cache`), więc po restarcie z zachowanym cache
blokowanie wraca natychmiast. Przy `fast` Blocky wstaje i rozwiązuje nazwy nawet wtedy, gdy
wszystkie źródła list są niedostępne. Jeśli wolisz zachować `failOnError`, przywróć tę wartość
w `/opt/blocky/config.yml` po migracji — pamiętaj, że awaria wszystkich źródeł w grupie zatrzymuje
wtedy cały DNS.

## Utwardzenie kontenerów

Flagi ustawia `install.sh` w chwili tworzenia kontenera.

| Kontener | `--pids-limit` | `no-new-privileges` | Capability |
|---|---|---|---|
| `blocky` | 512 | **nie** | `--cap-drop ALL --cap-add NET_BIND_SERVICE` |
| `blocky-db` | 1024 | tak | domyślne |
| `blocky-prometheus` | 256 | tak | domyślne |
| `blocky-grafana` | 512 | tak | domyślne |

Blocky nie dostaje `no-new-privileges`, bo obraz to `scratch` z `USER 100`, a port 53 wiąże przez
file-caps na binarce. Jądro honoruje file-caps tylko wtedy, gdy `NET_BIND_SERVICE` jest w zbiorze
ograniczającym — dlatego po `--cap-drop ALL` zostaje `--cap-add NET_BIND_SERVICE` — a sama flaga
`no-new-privileges` wyłącza file-caps całkowicie: `bind()` na 53 kończy się `EPERM` i cała sieć
traci DNS. Blocky ma więc obcięte capability, ale nie tę flagę; pozostałe kontenery mają i jedno,
i drugie.

Limity procesów to wartości startowe, **nie zmierzone** na docelowym sprzęcie. Limit liczy procesy
i wątki w kontenerze; zbyt niski objawia się wpisami `can't create thread` albo
`fork: Resource temporarily unavailable` w `docker logs`. Podnieś go bez odtwarzania kontenera:

```bash
docker update --pids-limit 2048 blocky-db
```

Grafana dostaje też wyłączoną telemetrię: `GF_ANALYTICS_REPORTING_ENABLED`,
`GF_ANALYTICS_CHECK_FOR_UPDATES`, `GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES`
i `GF_ANALYTICS_FEEDBACK_LINKS_ENABLED` — wszystkie `false`.

**Istniejąca instalacja.** `install.sh` odtwarza `blocky-db`, `blocky-prometheus` i `blocky-grafana`
przy każdym uruchomieniu, więc te trzy dostają flagi przy najbliższym `bash install.sh`
(krótka przerwa w historii DNS i w monitoringu). `update.sh` ich nie dodaje: aktualizator zachowuje
`HostConfig` starego kontenera. Kontener `blocky` instalator tworzy wyłącznie wtedy, gdy go nie ma —
istniejący dostaje tylko restart. Aby utwardzić go bez ruszania reszty stosu, odtwórz go ręcznie
w oknie serwisowym (DNS nie odpowiada na czas podmiany), zachowując poprzedni kontener:

```bash
stamp=$(date -u +%Y%m%dT%H%M%S%6NZ)
image=$(docker inspect --format '{{.Image}}' blocky)
docker stop --timeout 60 blocky && docker rename blocky "blocky-before-$stamp"
docker update --restart=no "blocky-before-$stamp"
docker run -d --name blocky --label io.blockysetup.managed=true --restart unless-stopped --network host \
  --cap-drop ALL --cap-add NET_BIND_SERVICE --pids-limit 512 -e TZ=Europe/Warsaw \
  --mount type=bind,src=/opt/blocky/config.yml,dst=/app/config.yml,readonly \
  --mount type=volume,src=blocky_cache,dst=/app/cache "$image"
docker exec blocky /app/blocky healthcheck
dig @127.0.0.1 example.com +short    # dig pochodzi z pakietu dnsutils, instalator go nie dostarcza
```

Etykieta `io.blockysetup.managed` i referencja po identyfikatorze obrazu są akceptowane przez
`update.sh`, `migrate.sh` i `check-containers.py`. Ten ostatni odróżnia brak kontenera (demon sam
potwierdza „No such container") od awarii demona: przy niedostępnym demonie kończy się odmową,
zamiast pominąć kontenery i przejść dalej. Polecenie pomija `--log-driver`, więc kontener
zachowuje domyślny sterownik logów hosta (na DietPi `journald`); `install.sh` dla nowego kontenera
ustawia `json-file` z rotacją 3×10 MB.

Sprawdzenie flag na żywym kontenerze:

```bash
docker inspect --format '{{.HostConfig.PidsLimit}} {{.HostConfig.SecurityOpt}} {{.HostConfig.CapDrop}} {{.HostConfig.CapAdd}}' blocky
```

**Nie sprawdziliśmy na żywo** dwóch rzeczy: czy `no-new-privileges` nie przeszkadza entrypointowi
MariaDB (obraz opuszcza uprawnienia przez `gosu`, więc nie powinien) ani czy limity procesów nie są
za niskie dla Twojego ruchu. Pierwsze uruchomienie z nowymi flagami zrób z dostępem do konsoli.

## Panel WWW

Otwórz `http://IP_RPI:3001`, login `admin`.
Hasło nowej instalacji:

```bash
sed -n 's/^GF_SECURITY_ADMIN_PASSWORD=//p' /opt/blocky/monitoring/grafana.env
```

Jeżeli Grafana już wcześniej działała, użyj jej dotychczasowego hasła; powyższy plik go nie resetuje.

Jeżeli Grafana już istnieje — **choćby sam wolumen `blocky_grafana_data` przetrwał, a kontener
zniknął** — a `/opt/blocky/monitoring/grafana.env` nie zawiera `GF_SECURITY_ADMIN_PASSWORD`,
instalator **odmawia** startu: hasło administratora siedzi w bazie Grafany i nowe niczego w niej
nie zmieni. Odtwórz plik z kopii albo ustaw hasło ręcznie i dopisz je do pliku:

```bash
docker exec -it blocky-grafana grafana cli admin reset-admin-password 'NOWE_HASŁO'
printf 'GF_SECURITY_ADMIN_PASSWORD=NOWE_HASŁO\n' >> /opt/blocky/monitoring/grafana.env
```

Powyższe `docker exec` wymaga działającego kontenera `blocky-grafana`. Gdy przetrwał sam wolumen,
najpierw uruchom kontener z tego samego obrazu z podmontowanym `blocky_grafana_data` i wykonaj
w nim to polecenie — albo usuń wolumen `blocky_grafana_data`, jeśli chcesz zacząć od nowa
(instalator podpowiada to samo). Hasło z `grafana.env` pasuje do zachowanej bazy tylko wtedy, gdy
pochodzi z tej samej instalacji; po odtworzeniu wolumenu bez kontenera hasło z pliku może nie
pasować. Na końcu instalacja powie wtedy, że zachował się wolumen `blocky_grafana_data` bez
kontenera.

W **Dashboards → Blocky** znajdziesz dwa gotowe panele. Nie trzeba dodawać źródeł danych ani importować ID.
Statystyki zaczynają się od uruchomienia Prometheusa; historia DNS od włączenia `queryLog`.
Historia jest zapisywana co 10 sekund i przechowywana 7 dni; panele odświeżają się co 15 sekund.
Każda tabela pokazuje najwyżej 1000 najnowszych wpisów z wybranego zakresu czasu.

Prometheus przechowuje metryki maksymalnie 15 dni lub do osiągnięcia limitu 2 GB danych blokowych.
Dane Grafany, metryk i bazy są w trwałych wolumenach.

## Sieć i działanie DNS

Ustaw stały IP RPi lub rezerwację DHCP. W routerze ustaw ten IP jako DNS przekazywany klientom przez DHCP.
Klienci muszą mieć dostęp do RPi na UDP/TCP 53; przeglądarka do TCP 3001.
Prometheus (`127.0.0.1:9090`) i MariaDB (`127.0.0.1:3307`) są dostępne lokalnie.
API i metryki Blocky są na `127.0.0.1:4000` w nowej instalacji; na istniejącym serwerze
powiązanie zmienia dopiero `--bind-api-local` (opis: „Utwardzenie konfiguracji”).
Kontener DNS działa w host network.

```bash
dig @IP_RPI example.com +short
dig @IP_RPI googlesyndication.com +short
dig @IP_RPI ad2.doubleclick.net +short
```

`dig` pochodzi z pakietu `dnsutils`, którego instalator nie instaluje — doinstaluj go
(`apt-get install -y dnsutils`) albo użyj `nslookup` lub `getent hosts`.

Pierwszy test powinien zwrócić adres, dwa pozostałe `0.0.0.0`, o ile domeny nadal figurują na listach.
Sam `doubleclick.net` lub `ad.doubleclick.net` nie jest wiarygodnym testem tych list.

Grafana działa po **zwykłym HTTP na `0.0.0.0:3001`** — bez TLS, bez `GF_SERVER_ROOT_URL` i bez
`secure` na ciasteczkach. Każdy host w LAN widzi panel i może zgadywać hasło, a logowanie przesyła
dane otwartym tekstem. Dostęp spoza zaufanej sieci wymaga reverse proxy z TLS albo ograniczenia
zaporą.

## Konfiguracja DNS

`config.yml` zawiera:

- upstreamy DoH: Cloudflare, Google, Quad9, CZ.NIC i Digitale Gesellschaft; `parallel_best`;
- OISD big, HaGezi Pro i TIF; HaGezi Gambling jest zdefiniowana, ale nieprzypisana do klientów;
- DNSSEC, ochronę przed DNS rebinding, cache z prefetchingiem;
- metryki Prometheus i dyskowy cache list;
- limit zapytań na klienta: `rateLimit` — 100 zapytań na sekundę z burstem 200, osobno dla każdego
  adresu IPv4 (/32) i każdej podsieci IPv6 (/64); loopback (`127.0.0.1/32`, `::1/128`) bez limitu;
- `log.privacy: true` — w `docker logs` nie ma pełnych nazw domen ani adresów IP klientów;
- `queryLog.ignore.sudn: true` — zapytania o domeny specjalne nie trafiają do historii DNS.

Nie gwarantujemy, że konkretny upstream będzie najszybszy w każdej sieci.
Definicja nieaktywnej listy może nadal powodować jej pobranie i zużycie pamięci.

Te trzy ustawienia pochodzą z szablonu `config.yml` i dostają je **nowe instalacje**.
`install.sh` ani `migrate.sh` nie dopisują ich do istniejącej konfiguracji — na działającym serwerze
dodaj je ręcznie (`ignore` dopisz do istniejącej sekcji `queryLog`, nie jako drugą sekcję: powtórzony
klucz YAML jest odrzucany), a potem:

```bash
docker exec blocky /app/blocky validate --config /app/config.yml && docker restart blocky
```

Zapytania ponad limit Blocky odrzuca **po cichu** — bez odpowiedzi UDP i bez błędu DNS, więc klient
widzi timeout, a nie `REFUSED`. W logach pojawia się ostrzeżenie `rate-limiting: dropped query`,
a w metrykach liczniki `blocky_rate_limit_drops_total`, `blocky_rate_limit_cap_exhausted_total`
i `blocky_rate_limit_active_buckets`.

Po instalacji edytuj **aktywny** plik:

```bash
nano /opt/blocky/config.yml
docker exec blocky /app/blocky validate --config /app/config.yml && docker restart blocky
```

Skrypt generuje dane dostępowe lokalnie w `/opt/blocky/monitoring`, poza repozytorium.
Nie dodawaj aktywnej konfiguracji zawierającej hasło bazy do publicznego repo.
`/opt/blocky/config.yml` ma tryb 0644, bo kontener Blocky czyta ten plik jako nieuprzywilejowany
użytkownik obrazu (UID 100) — zawężenie uprawnień do 0600 zatrzymałoby start DNS. Dlatego katalog
`/opt/blocky` dostaje tryb **0700**: `install.sh` ustawia go od razu, a `migrate.sh` planuje krok
`harden-permissions`, gdy katalog jest czytelny dla innych. Kontenery montują pliki po inode, więc
zamknięcie katalogu nadrzędnego im nie szkodzi, a inne lokalne konta nie wejdą do środka i nie
przeczytają hasła bazy z DSN. Sama baza jest wystawiona tylko na `127.0.0.1:3307`. Pliki z hasłami
(`mariadb.env`, `grafana.env`) mają tryb 0600.

**Właściciel `/opt/blocky` i `config.yml` musi być rootem** — nie tylko tryb pliku, ale i to, kto
nim posiada. Inny właściciel podmieniłby plik przed startem kontenera albo odczytał DSN z
hasłem bazy, mimo ciasnego trybu katalogu. Kontrola działa **przed utworzeniem kontenerów**, ale
nie przed pierwszą zmianą na hoście: wcześniej instalator uruchamia `time-sync.sh --ensure-deps`
(może doinstalować pakiety zegara), włącza Dockera (`systemctl enable --now docker`), tworzy
`/opt/blocky/monitoring` i ustawia `chmod 0700 /opt/blocky`. Przy obcym właścicielu instalator
kończy się błędem (`/opt/blocky należy do <kto>, a musi należeć do roota (plik z hasłem bazy).`)
— te wcześniejsze kroki pozostają wykonane. `config.yml` jest zapisywany i dostaje tryb 0644
przed kontrolą własnego właściciela. Tryb `--units-only` w ogóle nie dotyka `/opt/blocky`, więc
tej kontroli nie wykonuje. Własność **repozytorium** (`require_root_owned_paths`) sprawdzana
jest jako pierwsza, przed jakąkolwiek zmianą. `migrate.sh` przy obcym właścicielu planuje krok
**`harden-owner`**, który przekazuje własność `/opt/blocky` i `config.yml` rootowi. Ten sam
wymóg dotyczy plików z hasłami: `mariadb.env` i `grafana.env` powinny należeć do roota
i mieć tryb 0600.

**Komentarze w `config.yml` przepadają przy zapisie przez skrypty.** `configure.py` (instalator,
`migrate.sh`) oraz wyłączenie `pprof` w `update.sh` przepisują cały plik przez `yaml.safe_dump`:
zostaje tylko nagłówek ze schematem i ostrzeżeniem. `restore.sh --config` **nie** używa `safe_dump` —
kopiuje plik z kopii bajt w bajt, więc komentarze z odtwarzanej kopii zostają; i tak jednak podmienia
całą treść `config.yml` na treść z kopii. Własne komentarze trzymaj poza `config.yml` albo odtwarzaj je
po każdej takiej operacji — kopia sprzed zapisu (`config.yml.backup-*`) je zachowuje.

`hostsFile.sources: /etc/hosts` czyta `/etc/hosts` **kontenera**, nie hosta: wpisy dodane na
Raspberry Pi nie zadziałają. Dla nazw z hosta użyj `customDNS` w `config.yml` albo zamontuj plik do
kontenera.

Szablon ogranicza pamięć cache: `caching.maxItemsCount: 50000` to miękki limit wpisów (0 = bez
limitu). Po jego przekroczeniu Blocky usuwa najstarsze wpisy, więc limit chroni Raspberry Pi przed
nieograniczonym wzrostem pamięci przy bardzo dużej liczbie unikalnych domen.

Nie włączaj `prometheus.enableClientLabel` na instalacji, której `ports.http` jest dostępny z LAN:
`{clientID}` z DoH podaje klient i nikt go nie uwierzytelnia, więc każdy host w sieci może tworzyć
nowe serie metryk aż do wyczerpania pamięci i dysku Prometheusa. Na instalacji z API związanym
z loopbackiem problem nie występuje.

## Migracja istniejącego serwera

`migrate.sh` wykrywa stan instalacji i wypisuje plan. Domyślnie **niczego nie zmienia** —
także na hoście: podgląd sprawdza zegar przez `time-sync.sh --check`, który nic nie włącza
i nic nie instaluje. Kontrola zegara z pełnym działaniem (włączenie usługi NTP, ewentualna
instalacja pakietu) uruchamia się dopiero z `--apply`.

```bash
bash /root/BlockySetup/migrate.sh            # podgląd stanu i planu
bash /root/BlockySetup/migrate.sh --apply    # wykonanie bezpiecznych kroków
bash /root/BlockySetup/migrate.sh --apply --bind-api-local   # dodatkowo API tylko na loopbacku
bash /root/BlockySetup/migrate.sh --apply --update   # migracja + aktualizacja obrazów
```

Wykrywane są: obrazy i wersje kontenerów, tryb sieci, montowania, wolumeny, zachowane kontenery
`NAZWA-before-DATA`, uprawnienia plików z hasłami oraz kluczowe ustawienia konfiguracji.
Wykonywane kroki są idempotentne: ponowne uruchomienie po przerwaniu kończy bezpiecznie.
`--apply` bierze tę samą blokadę co `update.sh`, `restore.sh` i `update-docker-engine.sh`,
więc równoległa aktualizacja kończy się odmową bez zmian.

Plan zawiera też krok `start-NAZWA` dla kontenera, który istnieje, ale nie działa (np. odzysk
przerwany między zmianą nazwy a startem, z `--restart=no`). `--apply` uruchamia go, przywraca
autostart `unless-stopped` i czeka na gotowość. Jeśli kontener zatrzymałeś celowo, sprawdź plan
przed wykonaniem. Kroków `start-blocky-db` i `recover-blocky-db` plan **nie zawiera**, dopóki na
wolumenie `blocky_db_data` działa kontener archiwalny `blocky-db-before-DATA`: dwie MariaDB na
jednym katalogu danych się wykluczają, więc migracja odmawia i wypisuje, który kontener trzyma
wolumen.

Migracja odmawia też wtedy, gdy stanu kontenerów nie da się ustalić: przy niedostępnym demonie
Dockera albo przy błędzie `docker inspect` jednego kontenera (w tym zachowanego `NAZWA-before-DATA`)
plan kończy się blokadą, a nie pustym planem — kontener o nieznanym stanie może działać na wolumenie
bazy, więc „nie wiem" nie może znaczyć „nie ma". Z tego samego powodu migracja odmawia, gdy
`mariadb.env` zawiera dwa wpisy tego samego klucza hasła (`MARIADB_PASSWORD`,
`MARIADB_ROOT_PASSWORD`): hasło odczytane „ostatnie" i „pierwsze" byłoby różne, a migracja nie
zgaduje, które jest obowiązujące. Tak samo `restore.sh`: w pliku env żywej bazy sprawdza oba klucze
hasła (`MARIADB_PASSWORD` i `MARIADB_ROOT_PASSWORD`), a w pliku env dołączonym do zrzutu —
`MARIADB_PASSWORD`; dwa wpisy sprawdzanego klucza kończą się **odmową**, a duplikaty pozostałych
zmiennych mu nie przeszkadzają.

Migracja **odmawia** również wtedy, gdy `blocky-db` nie publikuje portu `3307` na hoście
(`3307 -> 3306`): podgląd kończy się kodem 1, a `--apply` nie wykonuje żadnego kroku. DSN
w `config.yml` wskazuje `tcp(127.0.0.1:3307)`, więc kontener bez tego mapowania nie odpowiada na
zapytania Blocky, a historia DNS przestałaby działać po cichu. Odzysk zachowanego kontenera
dodatkowo sprawdza obraz, sieć hosta, montowanie `/opt/blocky/config.yml` oraz tożsamość bazy
(`MARIADB_USER`, `MARIADB_DATABASE`) zgodną z `mariadb.env` — zachowane archiwum wypromowane do
usługi musi spełniać te same warunki co kontener kanoniczny.

Krok `widen-log-entries-id` poszerza kolumnę `log_entries.id` z `INT` do `BIGINT`. Blocky tworzy ją
jako `INT AUTO_INCREMENT` i sam nigdy jej nie poszerza, a retencja kasuje wiersze bez resetowania
licznika — przy rzędu 50-100 zapytań na sekundę licznik 2^31 wyczerpie się po miesiącach i zapisy
historii zaczną padać. Krok wykonuje `ALTER TABLE log_entries MODIFY id BIGINT NOT NULL
AUTO_INCREMENT` **tylko dla typu `int`** i po zmianie sprawdza, że typ to `bigint`; ponowne
uruchomienie nic nie robi. `ALTER` przebudowuje tabelę i na ten czas blokuje zapisy — zaplanuj go
w oknie serwisowym. DNS działa dalej: Blocky ponawia zapisy w tle (`creationAttempts`,
`creationCooldown`), a własne `ALTER TABLE … ADD id` Blocky kończy się błędem 1060, który ignoruje,
więc poszerzenia nie cofa. Krok jest pomijany, gdy typu nie da się odczytać (baza zatrzymana albo
tabela `log_entries` jeszcze nie istnieje) — uruchom `migrate.sh` ponownie, gdy baza działa.
Ręczna kontrola:

```bash
docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky -e "SHOW COLUMNS FROM log_entries"'
```

Skrypt **odmawia** automatycznej zmiany przy nieznanym stanie (obcy obraz Blocky, inna sieć,
brak wolumenu `blocky_cache`, wolumen bazy bez kontenera i bez zachowanego kontenera, działający
kontener archiwalny na wolumenie bazy, hasło
zachowanego kontenera inne niż w `mariadb.env`, zbyt szerokie uprawnienia `mariadb.env`
lub `grafana.env`, uszkodzony lub nieparsowalny `config.yml`) i wypisuje powód.
Kontener `blocky` utworzony przez `update.sh` ma referencję obrazu po identyfikatorze i etykietę
`io.blockysetup.managed` — migracja go akceptuje, tak samo jak `update.sh` i `check-containers.py`;
obce obrazy bez tej etykiety nadal są odrzucane.
Zbyt szerokie uprawnienia naprawisz przed ponownym uruchomieniem:
`chmod 600 /opt/blocky/monitoring/mariadb.env /opt/blocky/monitoring/grafana.env`.
Aktualizację obrazów wykonuje `update.sh`.

Odzysk zachowanego kontenera przywraca mu też politykę `unless-stopped` (kontenery archiwalne mają
`--restart=no`), a nieudany start cofa nazwę, żeby kolejne uruchomienie znów zaplanowało odzysk.

Przed krokiem `widen-log-entries-id` skrypt wykonuje **zrzut bezpieczeństwa** bazy do
`/opt/blocky-backups/pre-migrate-DATA/` (katalog 0700, znacznik zakresu jak w `restore.sh`): `ALTER`
przebudowuje tabelę, więc powrót bez kopii byłby ręczny. `migrate.sh` odrzuca zdalny Docker
(`DOCKER_HOST`, `DOCKER_CONTEXT`, kontekst spoza `/var/run/docker.sock`), sprawdza repozytorium
obrazu, a nie samą etykietę `managed`, i weryfikuje hasło z `mariadb.env` względem żywego kontenera,
zanim przepisze DSN w `config.yml`. Tryb `config.yml` jest normalizowany do 0644 tak samo jak tryby
plików z hasłami.

Odzysk kontenera danych (`blocky-db`, `blocky-grafana`) z zachowanego `NAZWA-before-DATA` wymaga
jawnej zgody: `bash migrate.sh --apply --recover-data`. Bez tej flagi plan odmawia, bo starszy obraz
wstanie na wolumenie, który mógł już zmigrować.

## Wolumen bazy bez kontenera

Stan: wolumen `blocky_db_data` istnieje, a kontener `blocky-db` nie istnieje (przerwany przebieg
albo ręczne usunięcie kontenera). `install.sh` i `migrate.sh` odmawiają automatycznej zmiany,
dopóki nie da się potwierdzić hasła, którym wolumen został zainicjalizowany.

1. Sprawdź zachowane kontenery i porównaj hasła:

   ```bash
   docker ps -a --format '{{.Names}}' | grep '^blocky-db-before-'
   docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' blocky-db-before-DATA | grep MARIADB_PASSWORD
   grep MARIADB_PASSWORD /opt/blocky/monitoring/mariadb.env
   ```

2. Jeśli hasło z zachowanego kontenera jest inne niż w `mariadb.env`, a w `mariadb.env` jest
   błędne — zapisz kopię pliku, wpisz hasło z kontenera i uruchom ponownie instalator. Odtworzy
   kontener na wolumenie, z obrazu zachowanego kontenera:

   ```bash
   cp -p /opt/blocky/monitoring/mariadb.env "/opt/blocky/monitoring/mariadb.env.bak-$(date -u +%Y%m%dT%H%M%S)"
   nano /opt/blocky/monitoring/mariadb.env
   bash /root/BlockySetup/install.sh --recover-data
   ```

   Flaga `--recover-data` jest tu obowiązkowa: wolumen bazy istnieje, a kontenera
   `blocky-db` nie ma, więc instalator bez niej odmawia odtworzenia („Odzysk wymaga
   `--recover-data`"). Najpierw sprawdź obraz zachowanego kontenera, hasło i punkt
   montowania wolumenu, potem uruchom instalator z tą flagą.

3. Jeśli hasła nie da się ustalić (brak zachowanego kontenera), nie uruchamiaj instalatora.
   Odtwórz kontener ręcznie tym samym obrazem i hasłem, których używał wolumen, albo zresetuj hasło
   użytkownika `blocky` w bazie: uruchom tymczasowy kontener na tym wolumenie z `--skip-grant-tables`
   i `--skip-networking`, wykonaj `FLUSH PRIVILEGES`, a potem `ALTER USER 'blocky'@'%' IDENTIFIED BY 'nowe'`.
   Kontener tymczasowy nazwij inaczej niż `blocky-db` i **usuń go przed `bash install.sh`**
   (`docker rm -f NAZWA_TYMCZASOWA`): instalator obsługuje wyłącznie kontener o nazwie `blocky-db`,
   a działający kontener tymczasowy trzymałby wolumen i pisał do niego.
   Po zmianie hasła zaktualizuj `mariadb.env` i uruchom `bash install.sh`, który przepisze DSN
   w `/opt/blocky/config.yml`. **Tej procedury nie uruchamialiśmy w kontenerze** — wykonaj ją
   świadomie, z kopią wolumenu.

Po ręcznym resecie hasła **nie ma zachowanego kontenera** `blocky-db-before-DATA`, więc `install.sh`
nadal odmówi automatycznego odtworzenia kontenera: wymaga albo działającego `blocky-db`, albo
zachowanego kontenera, który potwierdza hasło. Odtwórz kontener ręcznie — tym samym obrazem, który
zainicjalizował wolumen, i z hasłem już wpisanym do `mariadb.env` — a dopiero potem uruchom
instalator:

```bash
docker run -d --name blocky-db --restart unless-stopped \
  -p 127.0.0.1:3307:3306 \
  --env-file /opt/blocky/monitoring/mariadb.env \
  --mount type=volume,src=blocky_db_data,dst=/var/lib/mysql OBRAZ_WOLUMENU
bash /root/BlockySetup/install.sh
```

Kontener musi wystawiać port `127.0.0.1:3307` — DSN w `config.yml` (dopisuje go
`configure.py`) wskazuje właśnie ten port, a bez mapowania MariaDB nasłuchiwałby na 3306
i historia DNS nie zapisywałaby się do czasu ponownego uruchomienia instalatora.

`--recover-data` (opis: „Migracja istniejącego serwera”) dotyczy wyłącznie sytuacji, w której
zachowany kontener istnieje; tutaj go nie ma, więc flaga niczego nie zmieni. Podniesienie wersji
silnika bazy na istniejącym katalogu danych jest nieodwracalne — nie podstawiaj nowszego obrazu.

Ta sama zasada obowiązuje teraz w `install.sh`: bez `--recover-data` instalator odmawia
automatycznego odtworzenia kontenera bazy z zachowanego kontenera — dlatego w kroku 2 powyżej
uruchamiamy instalator właśnie z tą flagą.

Odzysk w `install.sh` zatrzymuje działające kontenery archiwalne na wolumenie i **wyłącza autostart
każdemu dopasowanemu archiwum** (`docker update --restart=no`, także archiwom, które już stały;
polityka `no` zostaje bez zmian, a gdy polityki nie dało się odczytać, autostart też jest
wyłączany; niepowodzenie kończy się odmową). Nazwy faktycznie zatrzymanych kontenerów zapisuje
w dzienniku odzysku `/opt/blocky/.db-recovery-stopped.tmp`. Dziennik zostaje na dysku do
wycofania: przy błędzie albo przerwaniu wycofanie podnosi archiwa z powrotem — najpierw
wyłączając autostart nowemu `blocky-db`, żeby dwa kontenery nie wstały na jednym wolumenie —
i przywraca im `unless-stopped`. Nie podnosi ich, gdy nowy `blocky-db` już działa na tym samym
wolumenie (dwie MariaDB na jednym katalogu danych się wykluczają) albo gdy archiwum wciąż działa.
Nazwy archiwów, których wycofanie nie podniosło — oraz tych, których nie udało się podnieść —
zostają w dzienniku, żeby następny przebieg dokończył odzysk. Po udanej instalacji dziennik znika,
a archiwa zostają zatrzymane z wyłączonym autostartem: archiwum z ręcznie ustawionym
`--restart always` wstałoby po restarcie demona obok nowej bazy. Archiwum, które stało już przed
instalacją, do dziennika nie trafia (zapisujemy tylko kontenery faktycznie zatrzymane): wycofanie
go nie podnosi i nie przywraca mu polityki, więc ręcznie ustawiony `--restart always` zostaje
wyłączony także po nieudanej instalacji.

Dwa stany pokrewne, których powyższa procedura nie obejmuje:

- **Kontener `blocky-db` istnieje, ale jest zatrzymany** (np. po przerwanej instalacji wycofanie
  zatrzymało świeży kontener i wyłączyło mu autostart). Instalator traktuje go jak zwykły
  kontener do wymiany: zachowuje go pod nazwą `blocky-db-before-DATA` z wyłączonym autostartem
  i tworzy nowy na tym samym wolumenie, z obrazu zatrzymanego kontenera (bez podnoszenia wersji
  silnika). `--recover-data` nie jest tu potrzebne.
- **Na wolumenie działa kontener archiwalny `blocky-db-before-DATA`** (wycofanie podniosło go
  z powrotem), a `blocky-db` nie ma albo jest zatrzymany. Instalator odmawia: port 3307 jest
  zajęty przez kontener bazy BlockySetup — zatrzymaj archiwum przed instalacją
  (`docker stop NAZWA_ARCHIWUM`). `migrate.sh` w tym stanie też odmawia i nie planuje kroków
  `start-blocky-db` ani `recover-blocky-db`.

## Aktualizacja istniejącego środowiska

Jako root:

```bash
git -C /root/BlockySetup pull --ff-only && bash /root/BlockySetup/update.sh
```

Sam podgląd wybranych wersji, bez pobierania obrazów i restartowania kontenerów:

```bash
bash /root/BlockySetup/update.sh --check
```

`--check` wymaga działających czterech kontenerów (czyta ich stan, wolumeny i wersje obrazów),
ale niczego nie zmienia — także na hoście: zegar sprawdza `time-sync.sh --check`, który tylko
raportuje stan. Brak synchronizacji jest w tym trybie ostrzeżeniem, nie błędem.

`--check` bierze też tę samą wyłączną blokadę `/run/blockysetup-update.lock`, żeby nie czytać
stanu w trakcie cudzej aktualizacji: gdy blokadę trzyma `update.sh`, `migrate.sh --apply`,
`restore.sh`, `install.sh`, `update-docker-engine.sh`, sprzątanie kopii albo watchdog, podgląd
odmawia startu. Cotygodniowy timer zapisze wtedy porażkę jednostki — to nie jest błąd
aktualizatora.

Aktualizator wybiera najnowsze stabilne wydania Blocky, Prometheusa i Grafany z oficjalnych
GitHub Releases. MariaDB dostaje najnowszą poprawkę w **obecnej serii major.minor**
(np. 11.4.x pozostaje 11.4.x), z oficjalnego obrazu Docker Hub. Wydania testowe i obniżanie
rozpoznanej wersji są odrzucane. Wymaga dostępu do GitHub API, Docker Hub i rejestrów obrazów;
błąd pobrania metadanych lub obrazu przerywa pracę przed zatrzymaniem usług. Nie aktualizuje
DietPi, pakietów APT ani Docker Engine.

Aktualizacja **odmawia** startu, gdy katalog `/opt/blocky` albo `config.yml` nie należy do
roota: `update.sh` kończy się komunikatem „/opt/blocky musi należeć do roota — aktualizacja
wstrzymana”, a host nie zostaje zmieniony (kontrola właścicieli działa przed doinstalowaniem
zależności zegara i przed zmianą kontenerów). W trybie `--check` to samo jest tylko
ostrzeżeniem („Ostrzeżenie: /opt/blocky musi należeć do roota — aktualizacja zostanie
odmówiona”) i nie blokuje podglądu wersji. Wymóg właściciela opisuje rozdział o uprawnieniach
`/opt/blocky` powyżej.

| Flaga | Działanie |
|---|---|
| `--check` | tylko podgląd wybranych wersji |
| `--allow-major` | zezwala na zmianę wersji głównej (np. Grafana 12 → 13) oraz na aktualizację Grafany o nierozpoznanej wersji |
| `--min-free-gb N` | wymagane wolne miejsce przed kopią i pobieraniem obrazów (domyślnie 2) |
| `--keep-backups N` | ile najnowszych kopii zachować (domyślnie 5) |
| `--keep-containers N` | ile najnowszych kontenerów `NAZWA-before-DATA` zachować na usługę (domyślnie 3) |

**Zmiana wersji głównej wymaga `--allow-major`.** Wersja jest odczytywana z referencji obrazu, a gdy
kontener był utworzony z lokalnego ID obrazu — z etykiety `org.opencontainers.image.version`.
Jeśli wersji nie da się ustalić, aktualizator wypisuje ostrzeżenie i kontynuuje, z wyjątkiem Grafany:
bez `--allow-major` odmawia, bo migracja do unified storage jest jednokierunkowa. Grafana 13 migruje dashboardy do „unified storage"
jednokierunkowo: po migracji starsza wersja czyta nieaktualne tabele i powrót wymaga odtworzenia
kopii danych. Bez tej flagi aktualizator przerywa pracę **przed** pobraniem obrazów i bez zmian
w usługach.

Dla serwerów za wspólnym adresem IP można podać token GitHub w zmiennej środowiskowej
`BLOCKYSETUP_GITHUB_TOKEN` (lub `GITHUB_TOKEN`), aby nie wpadać w limit 60 zapytań na godzinę.
Token jest czytany wyłącznie ze środowiska i nigdy nie trafia do logów ani argumentów poleceń.
Pobieranie metadanych i obrazów jest ponawiane.

Przed aktualizacją tworzy prywatny katalog `/opt/blocky-backups/DATA/`: konfigurację (w tym
`monitoring/mariadb.env`), lokalne pliki Blocky, opis kontenerów oraz zrzut SQL **schematu
`blocky`** wraz z plikiem `mariadb.sql.scope`. Zrzut obejmuje tylko bazę `blocky`: konta
i uprawnienia pochodzą z `mariadb.env`, a przywrócenie ich ze zrzutu cofałoby hasła do stanu
z chwili kopii. Gdy kontener bazy nie zna hasła root (starsze instalacje
z `MARIADB_RANDOM_ROOT_PASSWORD`), zrzut wykonuje właściciel bazy. Przed zmianą obrazu MariaDB
lub Grafany kopiuje także ich katalog danych po zatrzymaniu danego kontenera — wcześniej mierzy
jego rozmiar i wymaga odpowiedniego zapasu miejsca; nieudana kopia jest usuwana, a usługa wraca
do działania. Kopię wykonuje `docker cp -a`, więc zachowuje właściciela plików (Grafana 472,
MariaDB `mysql`) — bez tego odtworzony wolumen nie wstałby pod użytkownikiem obrazu.
Znacznik `mariadb.sql.scope` powstaje **przed** zrzutem jako `incomplete` i dopiero po udanym
zrzucie zostaje nadpisany właściwym zakresem: przerwany zrzut zostawia w katalogu kopii
`incomplete`, a `restore.sh` takiej kopii nie odtworzy.
Kopie i stare kontenery `NAZWA-before-DATA` nie są automatycznie usuwane po jednej
aktualizacji; sprzątanie zachowuje ostatnie N wpisów. Kopie zawierają hasła i historię DNS:
katalog konkretnej kopii (`/opt/blocky-backups/DATA/`) ma tryb 0700. Katalog nadrzędny
`/opt/blocky-backups` skrypty też ustawiają na 0700 — `update.py` przy zakładaniu kopii,
`migrate.py` przy zrzucie bezpieczeństwa i `restore.sh` przy własnym katalogu bezpieczeństwa —
i robią to jawnym `chmod`, więc tryb 0700 dostaje także katalog istniejący wcześniej, a nie
tylko świeżo utworzony. Dzięki temu inne lokalne konta nie widzą nawet nazw kopii.

Aktualizacja powoduje krótkie przerwy w usługach; DNS podczas wymiany Blocky, zapis historii
podczas wymiany MariaDB. Grafana może potrzebować kilku minut na migrację bazy; skrypt czeka
do 10 minut na gotowość każdej usługi. Nie przerywaj go podczas wymiany kontenerów.

Konfigurację Blocky waliduje **tylko wtedy, gdy zmienia się obraz Blocky** — aktualizacja samej
bazy albo Grafany nie jest blokowana przez walidację niezwiązaną z tymi usługami.

Aktualizator i migracja odrzucają kontener `blocky` z wolumenem `blocky_cache` zamontowanym tylko
do odczytu (Blocky nie zapisałby pobranych list), a tryb zapisu dodatkowo pilnuje, żeby
`/opt/blocky` należał do roota i miał 0700, a `config.yml` 0644 — także wtedy, gdy żaden obraz
się nie zmienia. Updater obsługuje też SIGTERM: przerwany przebieg cofa utwardzenie `pprof`
i podnosi zatrzymany kontener.

Gdy utworzenie kontenera się nie uda — także przy błędzie zmiany nazwy albo wyłączenia autostartu
kontenera archiwalnego — aktualizator przywraca nazwę, pierwotną politykę restartu, uruchamia
poprzedni kontener i czeka na jego gotowość. Jeśli **nowy Blocky** nie przejdzie kontroli
gotowości, aktualizator automatycznie usuwa nowy kontener, przywraca poprzedni i czeka na jego
gotowość — DNS wraca bez interwencji. Dla MariaDB i Grafany nie wykonuje automatycznego
downgrade: mogły już zmigrować dane. Poprzedni kontener zostaje wtedy zatrzymany pod nazwą
`NAZWA-before-DATA`, a nowy działa pod nazwą `NAZWA`.

Powrót do poprzedniej wersji silnika bazy wymaga odtworzenia **katalogu danych** z kopii
`blocky-db-data`, zrobionej przed uruchomieniem nowego obrazu. `restore.sh --database` tego nie
robi: importuje zrzut SQL do istniejącego kontenera `blocky-db`, więc przywraca zawartość
schematu, a nie wersję silnika. Kolejność jest istotna: nowy kontener musi zniknąć, zanim stary
obraz dostanie wolumen.

```bash
backup=/opt/blocky-backups/DATA
docker rm -f blocky-db                                    # nowy kontener nie może zapisać do wolumenu
image=$(docker inspect --format '{{.Config.Image}}' blocky-db-before-DATA)
docker run --rm --user 0 --entrypoint sh \
  --mount type=volume,src=blocky_db_data,dst=/dst \
  --mount type=bind,src=$backup/blocky-db-data,dst=/src,readonly \
  "$image" -c 'set -e
      rm -rf /dst/.restore-tmp && mkdir /dst/.restore-tmp
      cp -a /src/. /dst/.restore-tmp/
      find /dst -mindepth 1 -maxdepth 1 ! -name .restore-tmp -exec rm -rf {} +
      find /dst/.restore-tmp -mindepth 1 -maxdepth 1 -exec mv {} /dst/ \;
      rmdir /dst/.restore-tmp
      chown -R mysql:mysql /dst'
docker rename blocky-db-before-DATA blocky-db
docker update --restart=unless-stopped blocky-db
docker start blocky-db
```

Przy **Grafanie** obowiązuje ta sama kolejność, a właścicielem plików musi zostać użytkownik
obrazu (UID 472, grupa 0) — inaczej Grafana nie otworzy swojej bazy do zapisu:

```bash
backup=/opt/blocky-backups/DATA
docker rm -f blocky-grafana                               # nowy obraz nie może ponownie dotknąć wolumenu
image=$(docker inspect --format '{{.Config.Image}}' blocky-grafana-before-DATA)
owner=$(docker run --rm --entrypoint sh "$image" -c 'echo "$(id -u):$(id -g)"')
docker run --rm --user 0 --entrypoint sh \
  --mount type=volume,src=blocky_grafana_data,dst=/dst \
  --mount type=bind,src=$backup/blocky-grafana-data,dst=/src,readonly \
  "$image" -c "set -e
      rm -rf /dst/.restore-tmp && mkdir /dst/.restore-tmp
      cp -a /src/. /dst/.restore-tmp/
      find /dst -mindepth 1 -maxdepth 1 ! -name .restore-tmp -exec rm -rf {} +
      find /dst/.restore-tmp -mindepth 1 -maxdepth 1 -exec mv {} /dst/ \;
      rmdir /dst/.restore-tmp
      chown -R $owner /dst"
docker rename blocky-grafana-before-DATA blocky-grafana
docker update --restart=unless-stopped blocky-grafana
docker start blocky-grafana
```

`restore.sh --grafana --yes` odtwarza **dane** na obrazie bieżącego kontenera — nie zmienia
wersji Grafany. Powrót z 13 do 12 wymaga procedury powyżej.

Jeśli aktualizacja została przerwana (zanik prądu, Ctrl-C) i kontener nie istnieje albo jest
zatrzymany, `update.sh` odmawia startu. Najpierw odtwórz stan: `bash migrate.sh --apply` przywraca
zachowane kontenery (wraz z polityką restartu) i uruchamia te, które istnieją, ale nie działają.
Potem sprawdź `docker ps` i dopiero uruchom `bash update.sh`.

Po aktualizacji używaj `update.sh`, nie instalatora.
Lista blokowania odświeża się niezależnie, według `refreshPeriod` (domyślnie 24h).

Jeśli aktualizacja została przerwana i brakuje kontenera `blocky-db` albo `blocky-grafana`, a zachowany
jest `NAZWA-before-DATA`, `migrate.sh --apply` bez `--recover-data` odmówi automatycznego odzysku —
użyj `bash migrate.sh --apply --recover-data`.

Kopia danych Grafany ma własny znacznik kompletności `blocky-grafana-data.scope`: powstaje przed
`docker cp` jako `incomplete`, a po udanej kopii dostaje właściwy zakres. `restore.sh --grafana`
odmawia odtworzenia kopii z `incomplete`. Gdy kontener bazy nie zna hasła root, zrzut wykonuje
właściciel bazy i dostaje znacznik `blocky-only-no-routines` — `restore.sh` traktuje go jak
`blocky-only` i ostrzega, że kopia nie zawiera procedur ani zdarzeń; wyzwalacze zachowuje, bo
`mariadb-dump` dołącza je domyślnie.

Sprzątanie historii obejmuje też kopie konfiguracji `config.yml.backup-*` w `/opt/blocky` (zostaje 5
najnowszych) oraz katalogi bezpieczeństwa `pre-restore-*` i `pre-migrate-*` w `/opt/blocky-backups`
(zostają 3 najnowsze). Tą samą regułą i tym samym limitem objęte są kopie
`config.yml.pre-recover-*`: treść, którą odzysk zastąpił, gdy `config.yml` był pusty albo
uszkodzony (kopia powstaje obok pliku, zanim jego treść zostanie podmieniona). Kopia niesie DSN
z hasłem bazy, więc powstaje w trybie 0600.

## Odtwarzanie z kopii

```bash
bash /root/BlockySetup/restore.sh --backup /opt/blocky-backups/DATA --config
bash /root/BlockySetup/restore.sh --backup /opt/blocky-backups/DATA --database --yes
bash /root/BlockySetup/restore.sh --backup /opt/blocky-backups/DATA --grafana --yes
bash /root/BlockySetup/restore.sh --backup /opt/blocky-backups/DATA --all --yes
```

Flagi: `--backup KATALOG` (wymagana), `--config`, `--database`, `--grafana`, `--all`, `--yes`
(zgoda na nadpisanie danych i zmianę portów), `--allow-incomplete-dump` (zrzut bez znacznika
końca), `--allow-empty-schema` (pusty schemat po imporcie) oraz `--allow-missing-log-entries`
(zrzut bez definicji tabeli `log_entries`; skrypt nie wymaga jej też **po imporcie** — historia
DNS zniknie wtedy z bazy).

Skrypt bierze tę samą blokadę co `update.sh`, `migrate.sh` i `update-docker-engine.sh` — przy
trwającej aktualizacji odmawia startu, zamiast odtwarzać dane w trakcie wymiany kontenerów.
Wymaga roota.

Odtworzenie konfiguracji zachowuje poprzedni plik jako `config.yml.pre-restore-DATA`, waliduje
kopię obrazem Blocky i przy błędzie wraca do poprzedniej wersji. Jeśli konfiguracja jest poprawna
składniowo, ale Blocky po restarcie nie wstanie, skrypt również przywraca poprzedni plik
i restartuje kontener. Odtworzenie bazy i wolumenu Grafany nadpisuje dane, dlatego wymaga `--yes`.

Zakres zrzutu bazy skrypt odczytuje z `mariadb.sql.scope`:

| Zawartość kopii | Zachowanie `restore.sh --database` |
|---|---|
| `blocky-only` (kopie z tej gałęzi) | odtwarza wyłącznie schemat `blocky` — hasła i uprawnienia zostają takie jak teraz |
| `all-databases` | odtwarza cały zrzut jako root i **ostrzega**, że tabele uprawnień wrócą do stanu z chwili kopii; wymaga hasła root w kontenerze |
| stara kopia bez znacznika | zakres rozpoznaje sam skrypt: `all-databases`, gdy zrzut zawiera schemat `mysql` (instrukcja `USE` albo `CREATE DATABASE` z nazwą `mysql`), w przeciwnym razie `blocky-only` |
| `incomplete` | **odmawia** — zrzut bazy został przerwany w trakcie aktualizacji |
| `blocky-only-no-routines` | zrzut właściciela bazy: odtwarza schemat `blocky` i **ostrzega**, że kopia nie ma procedur ani zdarzeń (wyzwalacze zachowuje — `mariadb-dump` dołącza je domyślnie) |
| inna wartość niż wymienione | **odmawia** — skrypt nie wie, co obejmuje kopia (znane są tylko `blocky-only`, `blocky-only-no-routines`, `all-databases` i `incomplete`) |

Po odtworzeniu skrypt sprawdza, czy użytkownik `blocky` loguje się hasłem z `mariadb.env`
obowiązującego po odtworzeniu (ze środowiska kontenera tylko wtedy, gdy pliku nie da się
odczytać; źródło hasła skrypt wypisuje), a pusty schemat — zero tabel — kończy się błędem,
chyba że podasz `--allow-empty-schema`. Przed usunięciem schematu skrypt wymaga też, żeby
zrzut zawierał tabelę `log_entries`, jeśli żywa baza ją ma: odtworzenie kopii bez historii
DNS nie może przejść jako sukces. Liczy się **definicja** tabeli w schemacie `blocky` — zrzut
musi zawierać `CREATE TABLE log_entries` (ewentualnie `CREATE TABLE IF NOT EXISTS log_entries`).
Komentarze SQL (`--` do końca linii i `/* … */`, także wieloliniowe) są przed dopasowaniem
usuwane, więc definicja w komentarzu się nie liczy; sama instrukcja `INSERT` definicji nie
zastępuje. Cudzysłowy chronią treść: `/*` wewnątrz wartości tekstowej nie otwiera komentarza,
a `--` w wartości tekstowej nie obcina wiersza. O schemacie decyduje ostatnie `USE` przed
definicją, a zrzut bez żadnego `USE` importujemy do `blocky`. Definicja `log_entries` w **innym**
w `blocky`, ale sama nie wystarcza. Dwie definicje w `blocky` albo definicja, której schematu nie
da się ustalić, oznaczają odmowę — także z `--allow-missing-log-entries`, bo nie wiadomo, która
definicja trafi do odtworzonego schematu.
Bez definicji w `blocky` skrypt kończy pracę błędem, a `--allow-missing-log-entries` omija tę
bramkę: skrypt wypisuje ostrzeżenie, że historia DNS zniknie z bazy, i odtwarza mimo to.
Po imporcie skrypt sprawdza w odtworzonej bazie (`information_schema.tables`), czy tabela
`blocky.log_entries` naprawdę jest: brak tabeli albo nieczytelna odpowiedź kończy pracę błędem
i zostawia Blocky zatrzymany ze ścieżką zrzutu bezpieczeństwa. Ta kontrola jest pomijana, gdy
użyto `--allow-missing-log-entries` — tabela i tak zniknie.
Kopia katalogu danych `blocky-db-data` nie jest używana przez `restore.sh` — to surowa
kopia na wypadek ręcznego odzysku (opis: „Aktualizacja istniejącego środowiska");
`blocky-grafana-data` jest używana przez `--grafana`.

Przed importem bazy skrypt zatrzymuje Blocky i wykonuje **zrzut bezpieczeństwa** bieżącego stanu
do `/opt/blocky-backups/pre-restore-DATA/` (katalog 0700; `mariadb.sql.scope` powstaje najpierw jako
`incomplete`). Nieudany zrzut albo brak znacznika `-- Dump completed on` kończy pracę bez importu
i z uruchomionym Blocky. Po `docker stop blocky` skrypt czeka, aż kontener naprawdę się zatrzyma
(`State.Running` = `false`, budżet 30 s) — `docker stop` wraca, gdy kontener jest dopiero w trakcie
zatrzymywania. Brak potwierdzenia przerywa pracę **przed** importem: baza pozostaje nietknięta,
a Blocky nie jest uruchamiany automatycznie. **Nieudany import zostawia Blocky zatrzymany** — baza
może być częściowo odtworzona, a start na niepełnych tabelach utrudniłby powrót; skrypt wypisuje
wtedy ścieżkę zrzutu bezpieczeństwa i polecenie powrotu
(`bash restore.sh --backup /opt/blocky-backups/pre-restore-DATA --database --yes`).

Katalog bezpieczeństwa zawiera też `mariadb.env` opisujący **żywą** bazę w chwili zrzutu: w trybie
`--all` jest to kopia sprzed podmiany konfiguracji, bo plik w `/opt/blocky` został już zastąpiony
hasłem z odtwarzanej kopii. Powrót z `pre-restore-DATA` loguje się hasłem z tej kopii. Znacznik
`mariadb.sql.scope` w katalogu bezpieczeństwa opisuje zakres **zrzutu bezpieczeństwa** (argumenty
`mariadb-dump`), a nie zakres odtwarzanej kopii.

Hasło do zrzutu i importu pochodzi ze zmiennej kontenera bazy, a gdy ono przestaje pasować, skrypt
sięga po hasło z pliku env opisującego żywą bazę i podaje je na standardowym wejściu, nie w linii
poleceń. Kontrola po odtworzeniu używa hasła zależnego od zakresu: `all-databases` przywraca
tabele uprawnień, więc obowiązuje hasło z pliku `mariadb.env` dołączonego do kopii
(`$backup/mariadb.env` albo `$backup/config/monitoring/mariadb.env`); zrzut samego schematu `blocky`
uprawnień nie rusza, więc obowiązuje hasło żywej bazy. Źródło hasła skrypt wypisuje
(„Kontrola hasła po odtworzeniu: hasło z …").

Po udanym odtworzeniu bazy skrypt porównuje hasło z `/opt/blocky/monitoring/mariadb.env` z hasłem
odtworzonej bazy. Porównuje też hasło w DSN z hasłem w `mariadb.env` — to porównanie nie zależy
od hasła odtworzonej bazy, a puste hasło w `mariadb.env` nie wyłącza kontroli (para, której nie
da się porównać, nie jest parą spójną). Gdy z `config.yml` nie da się odczytać hasła DSN, skrypt
**odmawia**, tak samo jak przy sprawdzaniu kopii. Gdy hasło z `mariadb.env` i hasło odtworzonej
bazy różnią się, a `config.yml` ma sekcję `queryLog`, skrypt **nie uruchamia Blocky** i kończy
pracę błędem z instrukcją naprawy — zamiast zostawiać usługę z DSN-em, który nie zapisuje
historii DNS. Odtworzona para `config.yml` + `mariadb.env` zostaje wtedy na miejscu.
Sekcję `queryLog` skrypt rozpoznaje parserem YAML, więc zapis `"queryLog":` (poprawny YAML) też
uruchamia tę kontrolę; gdy obecności sekcji nie da się ustalić, skrypt odmawia i nie uruchamia
Blocky.

Nieudany import w trybie `--all` cofa parę `config.yml` + `mariadb.env` do kopii sprzed odtworzenia —
para wraca na dysk, zanim cokolwiek podniesie Blocky'ego, bo proces ma czytać pliki, które wróciły
na dysk, a nie te z odtwarzanej kopii. W tej ścieżce Blocky zostaje zatrzymany (baza może być
w połowie), a skrypt wypisuje polecenie `docker start blocky`. Przed operacją na bazie
skrypt rozróżnia cztery stany kontenera `blocky` — działa, zatrzymany, nie ma go albo stan nieznany —
i nieznany stan przerywa odtwarzanie, zamiast uznawać go za „zatrzymany". Przerwanie skryptu albo
błąd przed rozpoczęciem importu podnosi Blocky z powrotem; po rozpoczęciu importu Blocky zostaje
zatrzymany, a skrypt wypisuje polecenie `docker start blocky`. Przed każdym `docker start blocky`
skrypt czeka na faktyczne zatrzymanie kontenera (to samo okno zatrzymywania, co wyżej); bez
potwierdzenia Blocky zostaje zatrzymany, a komunikat mówi, że DNS pozostaje wyłączony. Gdy
`docker stop` zawiedzie, a odczyt stanu kontenera też, skrypt pyta demona drugi raz
(`docker container ls`); jeśli stanu nadal nie da się ustalić, zamiar podniesienia Blocky zostaje
zapisany, a komunikat zawsze mówi o DNS.

Odtworzenie wolumenu Grafany ma cztery kroki: kopia trafia do `.restore-tmp` i tam dostaje
właściciela z obrazu kontenera (dzięki temu działają też kopie zrobione `docker cp` bez `-a`), stare
dane jadą do `.restore-old`, nowe zajmują ich miejsce samymi `rename`, a Grafana startuje — dopiero
potwierdzone `/api/health` pozwala usunąć `.restore-old`. Jeśli Grafana nie wstanie albo podmiana
się wyłoży, skrypt wraca do `.restore-old`. Przebieg podmiany zapisują na wolumenie dwa znaczniki:
`.restore-phase` (stare dane leżą w całości w `.restore-old`) i `.restore-commit` (podmiana
dokończona) — po nich przerwany skrypt wie, czy ma dokończyć, czy wycofać. Pozostałości
`.restore-old`, `.restore-tmp`, `.restore-phase` albo `.restore-commit` z przerwanego odtwarzania
zatrzymują kolejną próbę: mogą być jedyną ocalałą kopią danych.

Przed podmianą skrypt musi znać stan kontenera `blocky-grafana`: działa, zatrzymany albo stan
nieznany — nieznany stan (błąd `docker inspect`) przerywa odtwarzanie **zanim** cokolwiek zmieni
na wolumenie, bo „nieznany" to nie „zatrzymany". Stany kontenerów skrypt czyta zresztą **zanim
cokolwiek zmieni**: `blocky-grafana` tylko wtedy, gdy odtwarzana jest Grafana, a `blocky` tylko
wtedy, gdy odtwarzana jest konfiguracja albo baza. Nieznany stan któregoś z nich przerywa
odtwarzanie, zanim podmieniona zostanie konfiguracja albo baza. Kontener celowo zatrzymany przed
odtwarzaniem zostaje zatrzymany także po nim. Przed podmianą skrypt sprawdza, czy wolumen jest
wolny — także wtedy, gdy Grafana była zatrzymana przed odtwarzaniem: inny kontener, który go
trzyma, albo błąd `docker ps` / `docker inspect` przerywa podmianę — nic na wolumenie nie
zostaje zmienione, a komunikat wypisuje nazwę trzymającego. Gdy Grafana została zatrzymana przez
sam skrypt, a podmiana się nie odbyła, skrypt podnosi ją przed przerwaniem — monitoring nie znika
z powodu bramki, a nie z powodu awarii. Powrót do `.restore-old` następuje wyłącznie po
potwierdzonym zatrzymaniu Grafany i potwierdzonym wolnym wolumenie; gdy powrót się nie powiedzie,
`.restore-old` zostaje, a **Grafana nie jest uruchamiana** — na wolumenie leżałyby dane, których
nie da się cofnąć. Gdy podmiana nie ruszyła wolumenu, uzgodnienie nie czeka na wolny wolumen —
nie ma czego wycofywać, więc Grafana wraca do pracy, jeśli to skrypt ją zatrzymał. Uzgodnienie
wolumenu po przerwaniu wykonuje się co najwyżej raz na przebieg.

Odtworzenie konfiguracji przywraca parę `config.yml` + `monitoring/mariadb.env` z chwili kopii, więc DSN
`queryLog` znów niesie hasło z tamtej kopii. Jeśli żywa baza ma już inne hasło, Blocky wstanie, ale
historia DNS przestanie się zapisywać. Przy samym `--config` skrypt tylko ostrzega: gdy kontener
`blocky-db` istnieje, sprawdza hasło z odtworzonego pliku na żywej bazie i wypisuje ostrzeżenie; przy
odtworzeniu bazy zamiast tego zatrzymuje Blocky i kończy się błędem (opis wyżej). Naprawa: wpisz hasło
żywej bazy w `/opt/blocky/monitoring/mariadb.env` i przepisz nim DSN — odtworzenie bazy z tej samej
kopii pomoże tylko przy zrzucie `all-databases`, bo tylko on przywraca tabele uprawnień:

```bash
python3 /root/BlockySetup/scripts/configure.py config \
  --directory /opt/blocky/monitoring --config /opt/blocky/config.yml --blocky-version v0.38.0
docker restart blocky
```

Skrypt przy okazji ponownie utwardza konfigurację (`fast`, `pprof`) i zachowuje kopię pliku.

`--config` sprawdza, czy kopia pochodzi z tej instalacji: wymaga `containers.json` i `plan.json`
w katalogu kopii oraz zgodności wolumenu cache, wolumenu bazy i trybu sieci z żywymi kontenerami.
Kopia bez tych plików (ręczny katalog albo kopia sprzed tej wersji) zostanie odrzucona. Gdy `ports`
w kopii różnią się od aktywnej konfiguracji, skrypt wymaga `--yes` — zmiana portów nasłuchu dotyczy
całej sieci. `--config` odtwarza razem z `config.yml` także `monitoring/mariadb.env` (DSN niesie
hasło), a celowo zatrzymanego Blocky'ego nie uruchamia.

Skrypt wymaga ponadto, żeby **żywy** kontener `blocky` montował `/opt/blocky/config.yml`
w `/app/config.yml` — inaczej odtwarzałby plik, którego Blocky nie używa. Przerwanie sygnałem
(INT/TERM) cofa parę `config.yml` + `mariadb.env` razem, tak samo jak błąd zapisu, a po udanym
zapisie tryb pliku wraca do 0644 (katalog 0700).

Przed odtworzeniem pary skrypt sprawdza jej **spójność**: hasło z DSN w `config.yml` kopii musi
się zgadzać z `MARIADB_PASSWORD` w `monitoring/mariadb.env` kopii. Niespójna para oznaczałaby, że
po odtworzeniu Blocky dostałby DSN, który nic nie zapisuje, więc skrypt odmawia, zanim cokolwiek
zmieni i zanim ruszy import bazy. Porównywane jest **wyłącznie hasło** — użytkownik, host, port
i nazwa bazy w DSN nie są sprawdzane, więc kopia z innym hostem czy portem, ale tym samym hasłem,
przejdzie kontrolę. Gdy z `config.yml` nie da się odczytać hasła DSN (sekcja `queryLog` jest
obecna, ale hasła nie ma), skrypt odmawia: nie potrafi potwierdzić spójności pary. Hasło może
zawierać `@` — separatorem jest ostatni `@` **przed ostatnim `/`** (tak jak bierze go sterownik
bazy), więc `@` w nazwie bazy nie jest separatorem. Na hoście bez
PyYAML skrypt rozpoznaje sekcję skanem tekstowym, który widzi też klucze w cudzysłowach
(`"queryLog":`, `"target":`); w trybie `--config` porównanie portów jest wtedy niemożliwe, więc
skrypt wymaga `--yes`.

Przed importem skrypt **usuwa schemat `blocky`** (`DROP DATABASE IF EXISTS blocky`, a gdy zrzut nie
zawiera `CREATE DATABASE` — zakłada pusty): import na istniejący schemat zostawiłby tabele i wiersze,
których nie ma w kopii. Błąd klienta przy `DROP` nie mówi, czy schemat zniknął, więc skrypt sprawdza
`information_schema.schemata`: schemat **jest** → nic nie zaimportowano, para wraca na miejsce,
a Blocky jest podnoszony z powrotem; schemat **zniknął** → baza jest zniszczona, więc Blocky
zostaje zatrzymany, a skrypt wskazuje zrzut bezpieczeństwa; stanu **nie da się ustalić** → Blocky
nie jest uruchamiany automatycznie, a komunikat podaje polecenie ręcznego sprawdzenia. Nieudane
ponowne utworzenie schematu zostawia Blocky zatrzymany i wskazuje zrzut bezpieczeństwa.

Zrzut bez znacznika końca (`-- Dump completed on`) jest traktowany jako ucięty: `restore.sh`
odmawia, chyba że podasz `--allow-incomplete-dump`. Kopia `blocky-grafana-data` musi zawierać
`grafana.db` z niepustym schematem (co najmniej jedna tabela i tabela `user`) i przechodzi
kontrolę `PRAGMA quick_check` — pusta albo zerobajtowa baza jest odrzucana, bo Grafana wstałaby
na świeżej bazie i przeszła `/api/health`. Po odtworzeniu skrypt liczy wiersze w tabelach
`dashboard` i `data_source` (tak nazywa się tabela datasourców w Grafanie 13.x) — w kopii
i w wolumenie — i porównuje je **osobno dla każdej tabeli**: odtworzenie jest wycofywane,
gdy kopia ma wiersze w danej tabeli, a wolumen nie ma w tej samej tabeli żadnego, czyli
Grafana wstała ze świeżą bazą zamiast odtworzonej. Reguła „wolumen nie ma w ogóle wierszy”
nigdy by nie zadziałała, bo provisioning tworzy dwa datasource. Częściowej utraty wierszy to
porównanie nie wykrywa. Kontrolę rozmiaru stosuje wyłącznie wtedy, gdy liczb wierszy nie da
się odczytać. W pierwszym przypadku skrypt wraca do `.restore-old`, a legalna kompakcja bazy
go nie wywołuje. Skrypt wymaga lokalnego Dockera i programu `python3`: `--config` potrzebuje
PyYAML (porównanie sekcji `ports`), `--database` — `python3` **i** PyYAML (bramka DSN i parser
zrzutu; brak któregokolwiek kończy pracę odmową przed pierwszą zmianą), a `--grafana` tylko modułu
`sqlite3` z biblioteki standardowej.

## Wdrożenie na produkcji — procedura

Skrypty były weryfikowane testami jednostkowymi, shellcheckiem i walidacją konfiguracji obrazem
Blocky (także konfiguracji wygenerowanej przez `configure.py`); **nie były uruchamiane w Dockerze
na docelowym systemie**. Całą procedurę wykonuj jako root, w oknie serwisowym. Przy wdrożeniu na
żywym serwerze:

1. Zrób kopię w układzie, który rozumie `restore.sh` — katalog z podkatalogiem `config/`,
   plikami `mariadb.sql` i `mariadb.sql.scope` oraz metadanymi `containers.json` i `plan.json`
   (bez nich `--config` odrzuci kopię):

```bash
DATA=/opt/blocky-backups/$(date -u +%Y%m%dT%H%M%S%6NZ)
mkdir -p "$DATA" && chmod 700 "$DATA"
cp -a /opt/blocky "$DATA/config"
docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb-dump -u root --databases blocky --single-transaction --routines --events --triggers' > "$DATA/mariadb.sql"
printf 'blocky-only\n' > "$DATA/mariadb.sql.scope"
# Metadane w formacie update.py: słownik {nazwa: docker inspect} i {nazwa: obraz}
python3 - "$DATA" <<'PY'
import json, subprocess, sys
from pathlib import Path

target = Path(sys.argv[1])
containers, plan = {}, {}
for name in ('blocky', 'blocky-db', 'blocky-prometheus', 'blocky-grafana'):
    inspected = subprocess.run(['docker', 'inspect', name], capture_output=True, text=True)
    if inspected.returncode == 0:
        containers[name] = json.loads(inspected.stdout)[0]
    image = subprocess.run(['docker', 'inspect', '--format', '{{.Config.Image}}', name],
                           capture_output=True, text=True)
    if image.returncode == 0:
        plan[name] = image.stdout.strip()
(target / 'containers.json').write_text(json.dumps(containers, indent=2))
(target / 'plan.json').write_text(json.dumps(plan, indent=2))
PY
```

   Zrzut wszystkich baz też jest dopuszczalny, ale `restore.sh` ostrzeże, że przywraca
   uprawnienia — wpisz wtedy `all-databases` w pliku `scope`. Katalogi danych MariaDB i Grafany
   kopiuje przed zmianą ich obrazów sam `update.sh`.
   Gdy kontener nie zna hasła root (starsze instalacje z `MARIADB_RANDOM_ROOT_PASSWORD`), zrzut
   wykonuje właściciel bazy: `docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD"
   mariadb-dump -u blocky --single-transaction blocky' > "$DATA/mariadb.sql"` — taki zrzut nie
   zawiera procedur ani zdarzeń (wyzwalacze ma, bo `mariadb-dump` dołącza je domyślnie), więc w pliku
   `scope` wpisz
   **`blocky-only-no-routines`** (dokładnie tę wartość zapisuje `update.sh` dla zrzutu właściciela).
   `blocky-only` zarezerwuj dla zrzutu roota wykonanego z `--routines`. `restore.sh` ostrzega
   o niepełnym zakresie tylko dla `blocky-only-no-routines`, więc kopia oznaczona jako
   `blocky-only` nie dostanie ostrzeżenia, mimo że procedur nie zawiera.

2. Obejrzyj plan: `bash migrate.sh` (nic nie zmienia, także zegara) i `bash update.sh --check`
   (wymaga działających czterech kontenerów).
3. Zastosuj utwardzenie: `bash migrate.sh --apply` — przełącza `blocking.loading.strategy` na
   `fast`, wyłącza `pprof` i uruchamia zatrzymane kontenery. Dodaj `--bind-api-local`, jeśli API
   ma być tylko na loopbacku.
4. Włącz watchdog bez przerywania usług: `bash install.sh --units-only --with-watchdog`
   (opcjonalnie `--with-update-timer`).
5. Zaktualizuj obrazy: `bash update.sh`. Najpierw jeden serwer. Po aktualizacji sprawdź
   `docker ps`, `dig @127.0.0.1 example.com`,
   `curl -fsS http://127.0.0.1:4000/api/blocking/status` oraz oba dashboardy w Grafanie.
6. Grafanę 12 → 13 aktualizuj świadomie: `bash update.sh --allow-major`. Powrót do 12 wymaga
   ręcznego odtworzenia wolumenu z obrazu zachowanego kontenera (sekcja „Aktualizacja
   istniejącego środowiska”) — `restore.sh --grafana --yes` odtwarza dane na **bieżącym**
   obrazie i wersji nie zmienia.
7. Jeśli coś pójdzie nie tak, masz `restore.sh --backup "$DATA" --config`, zachowane kontenery
   `NAZWA-before-DATA` oraz kopię z punktu 1.
   Kopia z punktu 1 ma już `containers.json` i `plan.json`, więc `--config` ją przyjmie.

## Synchronizacja czasu

Zły zegar hosta psuje cały stos, a objaw bywa mylący: wykresy w Grafanie są puste, bo Prometheus
zapisuje próbki z czasem hosta, a panel pokazuje okno liczone względem zegara przeglądarki. Przy
błędnym czasie upstreamy DoH (`https://…`) nie przechodzą walidacji certyfikatu, więc Blocky nie
rozwiązuje nazw, a listy blokowania się nie pobierają. Raspberry Pi 4 i starsze nie mają zegara RTC,
a Pi 5 wymaga podłączonej baterii — po zaniku prądu system startuje z ostatnio zapisanego czasu
i jest spóźniony o całą przerwę.

`install.sh`, `migrate.sh`, `update.sh` i `restore.sh` sprawdzają zegar **przed pierwszą zmianą** —
każdy z nich woła `scripts/time-sync.sh`, który:

1. czyta `NTPSynchronized` z `timedatectl`; zsynchronizowany zegar przechodzi bez żadnych zmian,
2. gdy zegar nie jest zsynchronizowany, sprawdza, czy działa już `chrony`, `chronyd`, `ntp`,
   `ntpsec`, `openntpd`
   albo `systemd-timesyncd` — działającej usługi **nie restartuje** i czeka na jej efekt,
3. jeśli żadna usługa NTP nie działa, włącza `systemd-timesyncd` (`timedatectl set-ntp true`,
   a przy braku pakietu odświeża listy APT i doinstalowuje `systemd-timesyncd`),
4. czeka do 60 s na synchronizację; gdy się nie doczeka, **przerywa kodem 1**, zanim cokolwiek
   zmieni, i wypisuje diagnostykę.

Tryby, które niczego nie zmieniają, wołają `scripts/time-sync.sh --check`: skrypt tylko raportuje
stan (kod 1 przy braku synchronizacji), nie włącza usługi, nie instaluje pakietu i nie czeka.
Korzystają z niego `migrate.sh` bez `--apply` oraz `update.sh --check`, więc podgląd planu działa
także na serwerze z niezsynchronizowanym zegarem — dostaje ostrzeżenie, nie przerwanie.
`update-docker-engine.sh` kontroluje zegar **przed** `apt-get update`: nieodświeżone indeksy APT
przy błędnym czasie dają fałszywe wyniki, a podpisane repozytorium Docker CE bywa odrzucane.
W trybie `--check` skrypt przerywa kodem 1, gdy zegara nie da się zsynchronizować.
Przy podejrzeniu błędnego czasu sprawdź najpierw `timedatectl status`.

`install.sh`, `migrate.sh --apply`, `update.sh` (bez `--check`) i `restore.sh` wołają skrypt
z `--ensure-deps`: przed kontrolą zegara doinstalowują pakiety, bez których `timedatectl` na
minimalnej instalacji Debiana w ogóle nie działa — `dbus` (szyna systemowa; skrypt uruchamia
też `dbus.service`) oraz `systemd-timesyncd` (tylko wtedy, gdy nie działa już `chrony`, `ntp`
ani `ntpsec`) — a potem włączają NTP przez `timedatectl set-ntp true`, co zostaje na kolejne
starty systemu. Dzięki temu zegar jest pilnowany także wtedy, gdy w chwili uruchomienia był
poprawny, ale nic go nie synchronizowało; inaczej po restarcie albo zaniku prądu znów by się
rozjechał. Tryby tylko do odczytu (`migrate.sh` bez `--apply`, `update.sh --check`) oraz
`BLOCKYSETUP_SKIP_TIME_CHECK=1` niczego nie instalują.

Skrypt nigdy nie przestawia zegara ręcznie. Na DietPi `systemd-timesyncd` bywa skonfigurowany
w trybie jednorazowym (boot + codziennie przez cron `dietpi-config`). `timedatectl set-ntp true`
włącza i uruchamia usługę, ale **nie zmienia trybu w `/boot/dietpi.txt`** — jeśli cron DietPi
zatrzyma ją po synchronizacji, zegar przestanie być pilnowany. Po pierwszym uruchomieniu sprawdź
`timedatectl status` i `systemctl status systemd-timesyncd`, także po restarcie hosta.
**Nie sprawdziliśmy tego na docelowym DietPi** — zweryfikuj to po instalacji.

Uwaga: samo włączenie usługi NTP może jednorazowo przestawić mocno spóźniony zegar — połączenia TLS
i znaczniki czasu w bazie mogą na chwilę ucierpieć. Dlatego `install.sh`, `migrate.sh --apply`,
`update.sh` i `restore.sh` uruchamiaj w oknie serwisowym, a nie w środku pracy użytkowników.

Kontrolę można pominąć świadomie:

```bash
BLOCKYSETUP_SKIP_TIME_CHECK=1 bash install.sh
```

Diagnostyka na serwerze:

```bash
timedatectl status
timedatectl timesync-status
systemctl status systemd-timesyncd
```

Naprawienie zegara nie przenosi danych zapisanych wcześniej z błędnym czasem: próbki Prometheusa
sprzed naprawy zostają w przeszłości, więc w panelach mogą być przerwy za tamten okres. Nowe dane
trafiają już we właściwe miejsce.

**Zanik prądu a start stosu.** Kontrolę zegara wykonują tylko uruchamiane ręcznie skrypty. Po zaniku
prądu kontenery wstają same, przez `--restart unless-stopped`, zanim NTP zdąży zsynchronizować
zegar — na Raspberry Pi bez baterii RTC system startuje z czasem sprzed przerwy. Przez ten czas
upstreamy DoH nie przechodzą walidacji certyfikatu, listy się nie pobierają, a próbki Prometheusa
mają zły czas. `blocky.service` (wariant systemd, nieużywany przez instalator) ma
`After=time-sync.target`, ale sam target bez usługi opóźniającej jego osiągnięcie synchronizacji nie
gwarantuje. Po dłuższej przerwie w zasilaniu sprawdź `timedatectl status`
i `dig @127.0.0.1 example.com`, zanim uznasz, że stos wstał poprawnie.

## Pilnowanie usług po zaniku prądu

`--with-watchdog` instaluje `/usr/local/sbin/blockysetup-watchdog` oraz timer systemd uruchamiany
co 5 minut. Skrypt bierze tę samą blokadę co `update.sh`, `migrate.sh`, `restore.sh`
i `update-docker-engine.sh` (`/run/blockysetup-update.lock`): gdy trwa inna operacja BlockySetup,
pomija kontrolę z wpisem w journalu, zamiast restartować kontener w trakcie wymiany. Bez dostępu do
blokady również kończy bez zmian.

Powód restartu może być dwojaki:

| Powód | Kiedy |
|---|---|
| `unhealthy` | kontener zgłosił co najmniej trzy kolejne nieudane kontrole healthcheck (Docker sam nie restartuje kontenera „unhealthy”) |
| sonda hosta | MariaDB, Prometheus albo Grafana nie odpowiedziały w dwóch kolejnych kontrolach (przy timerze co 5 minut ok. 10 minut) |

Blocky **nie ma sondy hosta**: watchdog restartuje go wyłącznie na podstawie statusu `unhealthy`
z `HEALTHCHECK` obrazu. Obrazy Blocky ≤ v0.35 (nadal wspierany punkt startowy migracji) nie mają
`HEALTHCHECK`, więc Docker nigdy nie zgłosi ich jako `unhealthy` i watchdog ich nie ruszy — skrypt
ostrzega o tym raz na dobę (UTC) w journalu. Znacznik ostrzeżenia leży w katalogu stanu
(`/run/blockysetup-watchdog`), a `/run` jest tmpfs, więc po restarcie hosta ostrzeżenie wraca
i od nowu zapisywane jest raz na dobę. Pilnowanie Blocky na starszym obrazie wymaga podniesienia
wersji albo własnego `HEALTHCHECK` w obrazie.

Obrazy MariaDB, Prometheusa i Grafany nie mają własnego `HEALTHCHECK`, więc Docker zgłasza je jako
`running` nawet wtedy, gdy usługa w środku się zacięła. Watchdog sonduje je z hosta:
`docker exec blocky-db healthcheck.sh --connect --innodb_initialized`,
`curl http://127.0.0.1:9090/-/ready` i `curl http://127.0.0.1:3001/api/health` — każdą trzy razy
co 5 sekund, żeby chwilowe potknięcie (np. zapis na karcie SD) nie wywołało restartu. Bez `curl`
sondy Prometheusa i Grafany są pomijane.

Skrypt restartuje wyłącznie kontenery, które **działają**. Nie uruchamia ani nie restartuje
kontenerów zatrzymanych celowo przez administratora — Docker zachowuje ostatni status zdrowia na
zatrzymanym kontenerze, więc „unhealthy i zatrzymany” nie oznacza awarii. Za restart po awarii
odpowiada `--restart unless-stopped`.

Liczniki żyją w `/run/blockysetup-watchdog`: `NAZWA` liczy restarty bez poprawy, `NAZWA.probe` —
nieudane sondy. Od trzeciego restartu wpis trafia do journala z priorytetem `user.err`, obserwacja
zdrowego kontenera zeruje oba liczniki, a restart zeruje licznik sond. `/run` jest tmpfs, więc
restart hosta zeruje eskalację — po ponownym uruchomieniu watchdog znów zaczyna liczyć od zera.
Nieudany `docker restart` nie jest sukcesem: watchdog wpisuje błąd do journala, **nie zeruje
licznika sond** (kolejna próba nie wymaga dwóch nowych nieudanych kontroli) i kończy przebieg
kodem 1 — jednostka systemd zapisze wtedy porażkę, zamiast udawać, że usługa wróciła.
Pozostałe usługi dostają swoją próbę mimo tej porażki: pętla nie kończy się na pierwszym
nieudanym restarcie, a kod 1 pojawia się dopiero po sprawdzeniu wszystkich.
`--with-update-timer` włącza cotygodniowe `update.sh --check`, które tylko raportuje dostępne wersje
i nie zmienia hosta (zegar sprawdza w trybie tylko do odczytu).
Na działającym serwerze jednostki zainstalujesz bez odtwarzania kontenerów:
`bash install.sh --units-only --with-watchdog`.

Liczniki zeruje wyłącznie potwierdzona obserwacja zdrowia — stan `2` z sondy (brak danych) ich nie
kasuje, więc udany `docker inspect` nie zeruje licznika restartów Blocky'ego. Brak katalogu stanu
kończy przebieg wpisem w journalu i kodem 1 zamiast cichego pomijania liczników.

Jednostki `blockysetup-watchdog.service` i `blockysetup-update-check.service` mają
`TimeoutStartSec=300` (wiszące `docker exec` albo `curl` nie trzymają jednostki bez końca),
`ProtectSystem=strict` z `ReadWritePaths=/run`, `PrivateTmp`, `NoNewPrivileges` i pusty
`CapabilityBoundingSet`.

## Osobna aktualizacja Docker Engine

```bash
git -C /root/BlockySetup pull --ff-only && bash /root/BlockySetup/update-docker-engine.sh
```

Podgląd wersji i symulacja APT:

```bash
bash /root/BlockySetup/update-docker-engine.sh --check
```

Skrypt odświeża indeksy APT i aktualizuje wyłącznie już zainstalowane oficjalne pakiety
Docker CE, CLI, containerd.io oraz dodatki Buildx, Compose i rootless (jeśli są zainstalowane).
Wybiera wersje z `https://download.docker.com/linux/debian`, kanał `stable`. Nie przeprowadza
`apt upgrade`, nie aktualizuje obrazów Blocky/Grafany/Prometheusa/MariaDB i nie usuwa blokad
`apt-mark hold`. APT może zaktualizować lub doinstalować wymagane zależności.

Przed instalacją zapisuje wersje pakietów, stan kontenerów i konfigurację Dockera
w `/opt/docker-engine-backups/DATA/` (tylko root). To kopia konfiguracji, nie danych wolumenów
ani plików DEB do automatycznego downgrade. Pakiety mogą zrestartować daemon i kontenery,
co powoduje krótką przerwę DNS. Skrypt sprawdza działanie silnika, gotowość czterech usług
BlockySetup i powrót wcześniej działających **usług BlockySetup** (tej samej czwórki). Nie
uruchamia kontenerów, które były zatrzymane przed aktualizacją. Gdy stanu usługi nie da się
potwierdzić (`docker inspect` zwraca błąd), skrypt sprawdza jej gotowość, ale **nie** zgłasza
sukcesu: kończy się kodem 1 także wtedy, gdy sonda gotowości przeszła. Wspólna blokada zapobiega
równoczesnemu uruchomieniu aktualizacji silnika i kontenerów. Gdy `apt-get install` się nie powiedzie, skrypt **próbuje
ponownie uruchomić demona** (nieudany `postinst` mógł go zatrzymać) i, o ile demon odpowiada,
**przywraca wcześniej działające usługi BlockySetup**; bez odpowiedzi demona kończy się
błędem z czytelnym komunikatem, żeby DNS nie został wyłączony.

Po udanej aktualizacji skrypt sprząta stare kopie silnika: zostawia najnowsze pięć katalogów
w `/opt/docker-engine-backups/` (domyślnie), a liczbę zmienia zmienna środowiskowa
`BLOCKYSETUP_KEEP_ENGINE_BACKUPS`. Usuwane są wyłącznie katalogi o nazwie
`znacznik-czasu-PID` (np. `20261211T112800-12345`); ręczne kopie o innej nazwie zostają
nietknięte.

`--check` odświeża indeksy APT, lecz nie instaluje pakietów ani nie restartuje usług.
Skrypt wymaga lokalnego Docker CE, systemd i APT; nie migruje instalacji `docker.io`.

Kontrola „brakujących kontenerów" obejmuje wyłącznie cztery usługi BlockySetup (`blocky-db`,
`blocky`, `blocky-prometheus`, `blocky-grafana`): obce kontenery na hoście nie blokują
aktualizacji silnika, a skrypt przywraca wyłącznie te cztery usługi, które działały przed
aktualizacją.

## Diagnostyka

```bash
docker ps
timedatectl status
docker logs --tail 100 blocky
docker logs --tail 100 blocky-db
docker logs --tail 100 blocky-prometheus
docker logs --tail 100 blocky-grafana
curl -fsS http://127.0.0.1:4000/api/blocking/status
curl -fsS http://127.0.0.1:9090/-/ready
curl -fsS http://127.0.0.1:3001/api/health
```

Puste wykresy w Grafanie zaczynają się od sprawdzenia zegara hosta — opis: „Synchronizacja czasu”.

Więcej: [MONITORING.md](MONITORING.md).

## Alternatywa: sam Blocky jako usługa systemd

`blocky.service` jest przeznaczony dla binarki `/usr/local/bin/blocky`, konfiguracji `/etc/blocky/config.yml`
i użytkownika systemowego `blocky`. Używa `CacheDirectory=blocky` dla `/var/cache/blocky`.
Nie uruchamiaj go jednocześnie z kontenerem na tym samym porcie 53.
Ten wariant nie jest używany przez `install.sh`, a szablon `config.yml` z repozytorium jest pisany
pod kontener (`blocking.loading.downloads.cachePath: /app/cache/lists`) — dla wariantu systemd
ustaw `cachePath: /var/cache/blocky/lists`.

`blocky.service` ma dodatkowo `LimitNOFILE=65536`, `SystemCallFilter=@system-service @resources
clone3 rseq`, `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`, `ProtectProc=invisible`,
`ProtectClock`, `UMask=0077` oraz `BindReadOnlyPaths` dla resolvera systemowego.
`ProtectProc=` włącza `MountAPIVFS=`, ale `MountAPIVFS=` ma skutek tylko razem z
`RootDirectory=`/`RootImage=`, a tych dyrektyw jednostka nie ma — `/run` w jednostce
pozostaje katalogiem hosta, **nie** pustym tmpfs. Ścieżki w `BindReadOnlyPaths=` są
opcjonalne („-"), więc jednostka wstanie także bez resolvera, a `/etc/resolv.conf`
wskazujące na `/run/systemd/resolve/stub-resolv.conf` pozostaje widoczne.
`ProtectHome=true` ukrywa `/root`: listy trzymane w `/root/blocky` trzeba przenieść poza
`/root` albo dopisać `BindReadOnlyPaths=`.

## Weryfikacja repozytorium

```bash
shellcheck install.sh update.sh update-docker-engine.sh migrate.sh restore.sh scripts/watchdog.sh scripts/time-sync.sh
python3 -m unittest discover -s tests -v
```

Te same kontrole uruchamia CI (`.github/workflows/ci.yml`) przy pushu na gałęzie `main`
i `hardening-2026-12` oraz w każdym pull requeście; dodatkowo waliduje obrazem Blocky v0.38.0
zarówno `config.yml` z repozytorium, jak i konfigurację wygenerowaną przez `configure.py`
(z `queryLog`, `prometheus`, `pprof` i cache list) — bez tego błąd w generatorze wyszedłby dopiero
na instalacji, czyli przy braku DNS. Testy `update-docker-engine.sh` wymagają roota, więc w CI
uruchamia je osobny krok przez `sudo`; lokalnie bez roota są pomijane.

Instalator przypina wersje nowych usług; ponowne uruchomienie zachowuje obrazy już istniejących kontenerów.
Nie pobiera konfiguracji ani dashboardów z zewnętrznych serwisów podczas instalacji.
Sprzątanie historii kopii i starych kontenerów korzysta z tej samej blokady co `update.py`
i trzyma ją przez cały czas sprzątania; przy zajętej blokadzie kończy się kodem 1 bez usuwania,
a instalator wypisuje, co usunął.
