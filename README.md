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
Poza DietPi zainstaluj najpierw Docker Engine. Instalator wymaga systemd, apt, Python 3 z PyYAML, curl i ss.

Flagi instalatora:

| Flaga | Działanie |
|---|---|
| `--monitoring-only` | dodaje monitoring do istniejącego kontenera Blocky |
| `--bind-api-local` | wiąże API HTTP Blocky z `127.0.0.1` (domyślnie **zachowuje obecne ustawienie**) |
| `--with-watchdog` | instaluje i włącza timer systemd pilnujący kontenerów |
| `--with-update-timer` | instaluje i włącza cotygodniowe sprawdzanie dostępnych aktualizacji |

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
Istniejącą sekcję `queryLog` zastępuje, zamiast dopisywać powtórzony klucz YAML.
Waliduje konfigurację i sprawdza DNS; przy nieudanym starcie przywraca poprzednią konfigurację.

Kontenery monitoringu o nazwach `blocky-db`, `blocky-prometheus` i `blocky-grafana` są odtwarzane
z zachowaniem ich wolumenów i istniejących obrazów. Dotychczasowe hasło Grafany pozostaje aktywne.
Skrypt sprawdza obrazy, wolumeny oraz hasło bazy przed zastąpieniem istniejących kontenerów.
Nie usuwa wolumenów. Nie nadpisuje pliku `mariadb.env` z wcześniejszej instrukcji.

Stare kontenery nie są usuwane, tylko zachowywane pod nazwą `NAZWA-before-DATA` z wyłączonym
autostartem. Dzięki temu przerwany przebieg (np. zanik prądu w połowie instalacji) nie zostawia
osieroconego wolumenu bazy — kolejne uruchomienie odzyskuje kontener, jeśli jego hasło zgadza się
z `mariadb.env`.

## Utwardzenie konfiguracji (odporne na zanik prądu)

| Ustawienie | Dlaczego |
|---|---|
| `blocking.loading.strategy: fast` | Przy `failOnError` Blocky, któremu po restarcie nie uda się pobrać list, **nigdy nie otwiera portu 53** — kontener działa, healthcheck zgłasza błąd, a Docker go nie restartuje. Przy `fast` DNS odpowiada od razu, a listy ładują się w tle z cache na dysku. |
| `pprof.enable: false` | Profiler Go pod `/debug` jest domyślnie włączony i byłby wystawiony na port HTTP. Wymaga Blocky ≥ v0.36 — starszy obraz odrzuca ten klucz. |
| `ports.http: 127.0.0.1:4000` | REST API Blocky nie ma autoryzacji: każdy host w LAN mógł wyłączyć blokowanie (`/api/blocking/disable`) albo wyczyścić cache. Prometheus i healthcheck używają `127.0.0.1`, więc działają dalej. **Domyślnie skrypty nie zmieniają tego ustawienia na istniejącym serwerze** — trzeba jawnie podać `--bind-api-local`. Nowa instalacja dostaje loopback z szablonu `config.yml`. |

Aby związać API z loopbackem na istniejącym serwerze, użyj `bash install.sh --bind-api-local`
lub `bash migrate.sh --apply --bind-api-local`. Aby wrócić do dostępu z LAN, ustaw w aktywnej
konfiguracji `ports.http: 4000`. Healthcheck obrazu sprawdza wyłącznie port DNS, więc zmiana
powiązania API nie wpływa na gotowość kontenera.

## Panel WWW

Otwórz `http://IP_RPI:3001`, login `admin`.
Hasło nowej instalacji:

```bash
sed -n 's/^GF_SECURITY_ADMIN_PASSWORD=//p' /opt/blocky/monitoring/grafana.env
```

Jeżeli Grafana już wcześniej działała, użyj jej dotychczasowego hasła; powyższy plik go nie resetuje.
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
API i metryki Blocky są na `127.0.0.1:4000`. Kontener DNS działa w host network.

```bash
dig @IP_RPI example.com +short
dig @IP_RPI googlesyndication.com +short
dig @IP_RPI ad2.doubleclick.net +short
```

Pierwszy test powinien zwrócić adres, dwa pozostałe `0.0.0.0`, o ile domeny nadal figurują na listach.
Sam `doubleclick.net` lub `ad.doubleclick.net` nie jest wiarygodnym testem tych list.

## Konfiguracja DNS

`config.yml` zawiera:

- upstreamy DoH: Cloudflare, Google, Quad9, CZ.NIC i Digitale Gesellschaft; `parallel_best`;
- OISD big, HaGezi Pro i TIF; HaGezi Gambling jest zdefiniowana, ale nieprzypisana do klientów;
- DNSSEC, ochronę przed DNS rebinding, cache z prefetchingiem;
- metryki Prometheus i dyskowy cache list.

Nie gwarantujemy, że konkretny upstream będzie najszybszy w każdej sieci.
Definicja nieaktywnej listy może nadal powodować jej pobranie i zużycie pamięci.

Po instalacji edytuj **aktywny** plik:

```bash
nano /opt/blocky/config.yml
docker exec blocky /app/blocky validate --config /app/config.yml && docker restart blocky
```

Skrypt generuje dane dostępowe lokalnie w `/opt/blocky/monitoring`, poza repozytorium.
Nie dodawaj aktywnej konfiguracji zawierającej hasło bazy do publicznego repo.

## Migracja istniejącego serwera

`migrate.sh` wykrywa stan instalacji i wypisuje plan. Domyślnie **niczego nie zmienia**:

```bash
bash /root/BlockySetup/migrate.sh            # podgląd stanu i planu
bash /root/BlockySetup/migrate.sh --apply    # wykonanie bezpiecznych kroków
bash /root/BlockySetup/migrate.sh --apply --bind-api-local   # dodatkowo API tylko na loopbacku
bash /root/BlockySetup/migrate.sh --apply --update   # migracja + aktualizacja obrazów
```

Wykrywane są: obrazy i wersje kontenerów, tryb sieci, montowania, wolumeny, zachowane kontenery
`NAZWA-before-DATA`, uprawnienia plików z hasłami oraz kluczowe ustawienia konfiguracji.
Wykonywane kroki są idempotentne: ponowne uruchomienie po przerwaniu kończy bezpiecznie.

Skrypt **odmawia** automatycznej zmiany przy nieznanym stanie (obcy obraz Blocky, inna sieć,
wolumen bazy bez kontenera i bez zachowanego kontenera, zbyt szerokie uprawnienia `mariadb.env`)
i wypisuje powód. Aktualizację obrazów wykonuje `update.sh`.

## Aktualizacja istniejącego środowiska

Jako root:

```bash
git -C /root/BlockySetup pull --ff-only && bash /root/BlockySetup/update.sh
```

Sam podgląd wybranych wersji, bez pobierania obrazów i restartowania kontenerów:

```bash
bash /root/BlockySetup/update.sh --check
```

Aktualizator wybiera najnowsze stabilne wydania Blocky, Prometheusa i Grafany z oficjalnych
GitHub Releases. MariaDB dostaje najnowszą poprawkę w **obecnej serii major.minor**
(np. 11.4.x pozostaje 11.4.x), z oficjalnego obrazu Docker Hub. Wydania testowe i obniżanie
rozpoznanej wersji są odrzucane. Wymaga dostępu do GitHub API, Docker Hub i rejestrów obrazów;
błąd pobrania metadanych lub obrazu przerywa pracę przed zatrzymaniem usług. Nie aktualizuje
DietPi, pakietów APT ani Docker Engine.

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

Przed aktualizacją tworzy prywatny katalog `/opt/blocky-backups/DATA/`: konfiguracja, lokalne
pliki Blocky, opis kontenerów i pełny zrzut SQL MariaDB. Przed zmianą obrazu MariaDB lub Grafany
kopiuje także ich katalog danych po zatrzymaniu danego kontenera. Kopie i stare kontenery
`NAZWA-before-DATA` nie są automatycznie usuwane po jednej aktualizacji; sprzątanie zachowuje
ostatnie N wpisów. Kopie zawierają hasła i historię DNS: katalog dostępny tylko dla roota.

Aktualizacja powoduje krótkie przerwy w usługach; DNS podczas wymiany Blocky, zapis historii
podczas wymiany MariaDB. Grafana może potrzebować kilku minut na migrację bazy; skrypt czeka
do 10 minut na gotowość każdej usługi. Nie przerywaj go podczas wymiany kontenerów.

Gdy utworzenie kontenera się nie uda, przywraca nazwę i uruchamia poprzedni kontener.
Jeśli **nowy Blocky** nie przejdzie kontroli gotowości, aktualizator automatycznie usuwa nowy
kontener, przywraca poprzedni i czeka na jego gotowość — DNS wraca bez interwencji.
Dla MariaDB i Grafany nie wykonuje automatycznego downgrade: mogły już zmigrować dane.
Przy takim powrocie należy odtworzyć kopię danych z tego samego uruchomienia, a dopiero potem
uruchomić poprzedni obraz.

Po aktualizacji używaj `update.sh`, nie instalatora.
Lista blokowania odświeża się niezależnie, według `refreshPeriod` (domyślnie 24h).

## Odtwarzanie z kopii

```bash
bash /root/BlockySetup/restore.sh --backup /opt/blocky-backups/DATA --config
bash /root/BlockySetup/restore.sh --backup /opt/blocky-backups/DATA --database --yes
bash /root/BlockySetup/restore.sh --backup /opt/blocky-backups/DATA --grafana --yes
```

Odtworzenie konfiguracji zachowuje poprzedni plik jako `config.yml.pre-restore-DATA`, waliduje
kopię obrazem Blocky i przy błędzie wraca do poprzedniej wersji. Odtworzenie bazy i wolumenu
Grafany nadpisuje dane, dlatego wymaga `--yes`.

## Wdrożenie na produkcji — procedura

Skrypty były weryfikowane testami jednostkowymi, shellcheckiem i walidacją konfiguracji obrazem
Blocky; nie były uruchamiane w Dockerze na docelowym systemie. Przy wdrożeniu na żywym serwerze:

1. Zrób kopię: `cp -a /opt/blocky /opt/blocky.kopia-$(date -u +%Y%m%dT%H%M%S)` oraz zrzut bazy
   (`docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb-dump -u root --all-databases' > kopia.sql`).
2. Obejrzyj plan: `bash migrate.sh` (nic nie zmienia) i `bash update.sh --check`.
3. Najpierw jeden serwer. Po aktualizacji sprawdź `docker ps`, `dig @127.0.0.1 example.com`,
   `curl -fsS http://127.0.0.1:4000/api/blocking/status` oraz oba dashboardy w Grafanie.
4. Grafanę 12 → 13 aktualizuj świadomie: `bash update.sh --allow-major`. Powrót do 12 wymaga
   odtworzenia kopii danych Grafany (`restore.sh --grafana --yes`).
5. Jeśli coś pójdzie nie tak, masz `restore.sh --backup /opt/blocky-backups/DATA --config`,
   zachowane kontenery `NAZWA-before-DATA` oraz kopię z punktu 1.

## Pilnowanie usług po zaniku prądu

`--with-watchdog` instaluje `/usr/local/sbin/blockysetup-watchdog` oraz timer systemd uruchamiany
co 5 minut. Skrypt restartuje wyłącznie kontenery, które zgłosiły co najmniej trzy kolejne nieudane
kontrole healthcheck (Docker sam nie restartuje kontenera „unhealthy"). Nie uruchamia kontenerów
zatrzymanych celowo przez administratora — za restart po awarii odpowiada `--restart unless-stopped`.
`--with-update-timer` włącza cotygodniowe `update.sh --check`, które tylko raportuje dostępne wersje.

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
BlockySetup i powrót pozostałych wcześniej działających kontenerów. Nie uruchamia kontenerów,
które były zatrzymane przed aktualizacją. Wspólna blokada zapobiega równoczesnemu uruchomieniu
aktualizacji silnika i kontenerów.

`--check` odświeża indeksy APT, lecz nie instaluje pakietów ani nie restartuje usług.
Skrypt wymaga lokalnego Docker CE, systemd i APT; nie migruje instalacji `docker.io`.

## Diagnostyka

```bash
docker ps
docker logs --tail 100 blocky
docker logs --tail 100 blocky-db
docker logs --tail 100 blocky-prometheus
docker logs --tail 100 blocky-grafana
curl -fsS http://127.0.0.1:4000/api/blocking/status
curl -fsS http://127.0.0.1:9090/-/ready
curl -fsS http://127.0.0.1:3001/api/health
```

Więcej: [MONITORING.md](MONITORING.md).

## Alternatywa: sam Blocky jako usługa systemd

`blocky.service` jest przeznaczony dla binarki `/usr/local/bin/blocky`, konfiguracji `/etc/blocky/config.yml`
i użytkownika systemowego `blocky`. Używa `CacheDirectory=blocky` dla `/var/cache/blocky`.
Nie uruchamiaj go jednocześnie z kontenerem na tym samym porcie 53.
Ten wariant nie jest używany przez `install.sh`.

## Weryfikacja repozytorium

```bash
shellcheck install.sh update.sh update-docker-engine.sh migrate.sh restore.sh scripts/watchdog.sh
python3 -m unittest discover -s tests -v
```

Te same kontrole uruchamia CI (`.github/workflows/ci.yml`) przy każdym pushu i pull requeście;
dodatkowo waliduje `config.yml` obrazem Blocky v0.38.0.

Instalator przypina wersje nowych usług; ponowne uruchomienie zachowuje obrazy już istniejących kontenerów.
Nie pobiera konfiguracji ani dashboardów z zewnętrznych serwisów podczas instalacji.
