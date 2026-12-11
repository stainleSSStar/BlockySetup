# Monitoring Blocky: statystyki i historia DNS

Instalacja: [README.md](README.md). Zalecana komenda dla działającego serwera:

```bash
bash install.sh --monitoring-only
```

Skrypt automatycznie instaluje i konfiguruje monitoring w Dockerze, z uwzględnieniem domyślnego
sterownika `journald` DietPi: dla kontenerów monitoringu jawnie ustawia `json-file` i rotację logów.
Kontener Blocky nie jest w trybie `--monitoring-only` odtwarzany, więc zachowuje swój dotychczasowy
sterownik logów — jego logi nadal czyta się przez `docker logs`.

## Co pokazuje Grafana

| Panel | Źródło | Informacje |
|---|---|---|
| Blocky — statystyki | Prometheus | stan DNS, blokowanie, liczba i tempo zapytań, klienci, p95 opóźnienia, cache |
| Blocky — historia DNS | MariaDB | czas UTC przeliczany przez Grafanę, IP i nazwa klienta, domena, rodzaj zapytania, wynik, powód, odpowiedź, czas obsługi |

W folderze **Blocky** dostępne są gotowe panele z repo. Nie wymagają wtyczek Grafany.
Tabela historii respektuje wybrany zakres czasu i pokazuje najwyżej 1000 najnowszych wpisów.
Wybierz krótszy przedział czasu, żeby przeglądać wcześniejsze fragmenty historii.
Jeśli nazwa klienta jest pusta, IP nadal identyfikuje urządzenie; nazwy zależą od konfiguracji reverse DNS.

Własne zapytanie w **Explore → BlockyLogs → Code**, format **Table**:

```sql
SELECT request_ts AS time,
       client_ip AS klient,
       question_name AS domena,
       response_type AS typ,
       reason AS powod
FROM log_entries
WHERE $__timeFilter(request_ts)
ORDER BY request_ts DESC
LIMIT 1000;
```

Blocky zapisuje daty do MariaDB w UTC (`loc=UTC`); źródło MySQL w Grafanie używa sesji `+00:00`.
Retencja historii: 7 dni. `queryLog.flushInterval`: 10 sekund.
Logi uruchomienia/błędów kontenerów pozostają dostępne przez `docker logs`; panel historii dotyczy zapytań DNS.

Szablon `config.yml` ma `queryLog.ignore.sudn: true`, więc zapytania o domeny specjalne
(np. `*.local`, `*.arpa`, `onion`) nie trafiają do `log_entries` i nie zobaczysz ich w panelu historii.
`log.privacy: true` oznacza z kolei, że w `docker logs blocky` nie ma pełnych nazw domen ani adresów
IP klientów — panel historii czerpie je z bazy, więc działa bez zmian. Kolumnę `log_entries.id`
poszerza do `BIGINT` krok `widen-log-entries-id` w `migrate.sh` (opis: „Migracja istniejącego
serwera” w README).

## Pliki i dane

| Lokalizacja | Zawartość |
|---|---|
| `/opt/blocky/config.yml` | aktywna konfiguracja DNS i queryLog |
| `/opt/blocky/monitoring/mariadb.env` | dane dostępowe bazy; uprawnienia 600 |
| `/opt/blocky/monitoring/grafana.env` | początkowe hasło nowej Grafany i hasło źródła MySQL; uprawnienia 600 |
| `/opt/blocky/monitoring/prometheus.yml` | zbieranie metryk z Blocky i Prometheusa |
| `/opt/blocky/monitoring/grafana/` | provisioning i definicje dashboardów |
| wolumen `blocky_db_data` | historia DNS w MariaDB |
| wolumen `blocky_prometheus_data` | metryki Prometheusa |
| wolumen `blocky_grafana_data` | użytkownicy i ustawienia Grafany |
| wolumen `blocky_cache` | pobrane listy blokowania |

`/opt/blocky/monitoring/prometheus.yml` powstaje z szablonu repo, ale cel zadania `blocky`
instalator renderuje z `ports.http` aktywnej konfiguracji — dlatego wdrożony plik może różnić się
od repozytoryjnego adresem celu.

Hasła i konfiguracja produkcyjna powstają poza checkoutem repozytorium.
Ponowna instalacja zachowuje hasła oraz wolumeny. Zmiana `GF_SECURITY_ADMIN_PASSWORD` w env nie resetuje
hasła już istniejącego użytkownika w bazie Grafany.

Odtwarzanie (`restore.sh --grafana`) wymaga w kopii `grafana.db` z niepustym schematem
(co najmniej jedna tabela i tabela `user`) oraz zgodności `PRAGMA quick_check`; pusta albo
zerobajtowa baza jest odrzucana, bo Grafana wstałaby na świeżej bazie i przeszła `/api/health`.
Przy odtwarzaniu zrzutu `all-databases` wracają stare hasła z `mysql.user`, a `grafana.env`
pozostaje bez zmian — skrypt ostrzega, że źródło danych `BlockyLogs` czyta hasło z `grafana.env`
i przestanie działać, dopóki hasła nie wrócą do spójności.

## Kontenery monitoringu

`install.sh` tworzy `blocky-db`, `blocky-prometheus` i `blocky-grafana` z `--pids-limit`
(1024 / 256 / 512) i `--security-opt no-new-privileges`, a Grafanie wyłącza telemetrię
(`GF_ANALYTICS_REPORTING_ENABLED`, `GF_ANALYTICS_CHECK_FOR_UPDATES`,
`GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES`, `GF_ANALYTICS_FEEDBACK_LINKS_ENABLED` — wszystkie `false`).
Limity procesów to wartości startowe, niezmierzone na docelowym sprzęcie; zbyt niski limit widać
w `docker logs` jako `can't create thread` albo `fork: Resource temporarily unavailable`. Podnieś go
bez odtwarzania kontenera: `docker update --pids-limit 2048 blocky-db`. Flagi kontenera `blocky`
i zachowanie istniejącej instalacji opisuje sekcja „Utwardzenie kontenerów” w README.

Grafana działa po **zwykłym HTTP na `0.0.0.0:3001`** — bez TLS, bez `GF_SERVER_ROOT_URL` i bez
`secure` na ciasteczkach. Każdy host w LAN widzi panel i może zgadywać hasło, a logowanie przesyła
dane otwartym tekstem. Dostęp spoza zaufanej sieci wymaga reverse proxy z TLS albo ograniczenia
zaporą.

## Limit zapytań na klienta

Szablon `config.yml` włącza `rateLimit`: 100 zapytań na sekundę na klienta z burstem 200, osobno dla
każdego adresu IPv4 (/32) i każdej podsieci IPv6 (/64); loopback jest na liście wyjątków. Zapytania
ponad limit Blocky odrzuca po cichu (bez odpowiedzi UDP), więc klient widzi timeout, a w logach
pojawia się ostrzeżenie `rate-limiting: dropped query`.

| Metryka | Znaczenie |
|---|---|
| `blocky_rate_limit_drops_total` (etykieta `protocol`) | liczba odrzuconych zapytań |
| `blocky_rate_limit_cap_exhausted_total` | odrzucenia nowego klienta, gdy skończyła się pamięć na wiadra |
| `blocky_rate_limit_active_buckets` | liczba aktywnych wiader, czyli klientów |

Limit nie jest ochroną przed DDoS — do tego służy zapora albo `fail2ban`; ogranicza natomiast
amplifikację z otwartego resolvera i rozbiegane skrypty. Na istniejącym serwerze ustawienie dodaje się
ręcznie (opis: „Konfiguracja DNS” w README).

## API i metryki Blocky

`ports.http` jest domyślnie związany z `127.0.0.1:4000`. REST API Blocky nie ma autoryzacji, więc
wystawienie go w LAN pozwalałoby każdemu hostowi wyłączyć blokowanie lub wyczyścić cache.
Prometheus zbiera metryki z `127.0.0.1:4000`, a healthcheck obrazu sprawdza wyłącznie port DNS 53 —
oba działają niezależnie od tego ustawienia. Profiler Go (`pprof`) jest wyłączony; wymaga Blocky ≥ v0.36.

Na istniejącym serwerze skrypty **nie zmieniają** powiązania API, dopóki nie podasz `--bind-api-local`
(`install.sh` lub `migrate.sh`). Aby wrócić do dostępu z LAN: `ports.http: 4000` w aktywnej konfiguracji.

Cel zadania `blocky` w `prometheus.yml` instalator renderuje z `ports.http`: przy
`ports.http: 192.168.x.x:4000` Prometheus zbiera metryki z tego adresu, a nie ze sztywnego
`127.0.0.1:4000`. Gdy adres zmienisz później ręcznie, `update.sh` ostrzeże o rozjazdzie — metryki
znikają bez błędu, więc sprawdź `up{job="blocky"}`.

Cel jest renderowany także dla adresu IPv6 (w nawiasach, np. `[fd00::5]:4000`) i dla nazwy
hosta, a parser obsługuje zarówno listę inline, jak i blokową oraz kilka celów w zadaniu —
podmienia wyłącznie cele zadania `blocky`, zostawiając pozostałe zadania i komentarze.

Przy renderowaniu cała lista celów zadania `blocky` jest zastępowana jednym adresem z `ports.http`,
a kolejne listy celów tego samego zadania dostają puste listy, żeby nie został żaden stary adres.
Kontrola zgodności (`prometheus_target.py --check` oraz ostrzeżenie `update.sh`) porównuje całą
listę wdrożonych celów: adres z `ports.http` musi być wśród nich, a komunikat wymienia wszystkie.
Porównanie pliku z repozytorium maskuje najpierw cele zadania `blocky` — maska idzie przez YAML,
a gdy PyYAML nie ma, przez tekst; **bez PyYAML wynik maski tekstowej nie jest walidowany**
(sprawdzenie, czy tekst nadal jest poprawnym YAML-em, wymaga PyYAML). Plik z powtórzonym
kluczem YAML zostaje nietknięty: `safe_load` nadpisuje taki klucz bez ostrzeżenia, więc maska
zatarłaby ślad po nim, a porównanie plików nie zgłosiłoby dryfu. Komentarz po `job_name` nie
psuje już renderowania.

Nie włączaj `prometheus.enableClientLabel` na instalacji, której `ports.http` jest dostępny z LAN:
`{clientID}` z DoH podaje klient i nikt go nie uwierzytelnia, więc każdy host w sieci może tworzyć
nowe serie metryk aż do wyczerpania pamięci i dysku Prometheusa. Na instalacji z API związanym
z loopbackiem problem nie występuje.

Niedostępna baza historii nie zatrzymuje Blocky: zapisywanie jest ponawiane w tle
(`queryLog.creationAttempts`, `creationCooldown`).

## Sprawdzenie pobierania metryk

```bash
curl -fsS 'http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22blocky%22%7D'
```

Wynik `value` powinien zawierać `1`. Poczekaj co najmniej 15 sekund od startu Prometheusa.
Wykresy wykorzystujące `rate(...[5m])` potrzebują kilku próbek.
W konsoli Grafany źródło **Prometheus** wskazuje `http://127.0.0.1:9090`, bo Grafana używa host network.

## Sprawdzenie historii

```bash
dig @127.0.0.1 example.com +short
dig @127.0.0.1 googlesyndication.com +short
```

`dig` pochodzi z pakietu `dnsutils`, którego instalator nie dostarcza — doinstaluj go
(`apt-get install -y dnsutils`) albo użyj `nslookup` lub `getent hosts`.

Po 10–30 sekundach odśwież panel historii. Historię można sprawdzić też bez Grafany:

```bash
docker exec blocky-db sh -c 'MYSQL_PWD="$MARIADB_PASSWORD" mariadb --user=blocky --database=blocky -e "SELECT request_ts,client_ip,question_name,response_type FROM log_entries ORDER BY request_ts DESC LIMIT 10"'
```

## Puste wykresy a zegar hosta

Prometheus zapisuje próbki z czasem hosta, a Grafana pokazuje okno liczone względem zegara
przeglądarki. Gdy zegar hosta był błędny, próbki leżą poza oknem panelu i wykres jest pusty, mimo
że baza i metryki działają. Sprawdź najpierw:

```bash
timedatectl status
timedatectl timesync-status
```

Po naprawie zegara nowe próbki trafiają we właściwe miejsce; próbki zapisane z błędnym czasem
zostają w przeszłości, więc w panelach mogą być przerwy za tamten okres. Zegar przed pierwszą
zmianą sprawdzają `install.sh`, `migrate.sh --apply`, `update.sh` i `restore.sh`; tryby tylko do
odczytu (`migrate.sh` bez `--apply`, `update.sh --check`) jedynie raportują jego stan, a
`update-docker-engine.sh` kontroluje zegar przed `apt-get update` (opis: „Synchronizacja czasu” w README).
Wszystkie tryby zapisu (`install.sh`, `migrate.sh --apply`, `update.sh` bez `--check`,
`restore.sh`) doinstalowują też pakiety `dbus` i `systemd-timesyncd`, gdy na hoście ich
brakuje, i włączają NTP na stałe — chyba że zegar pilnuje już inny demon (`chrony`, `ntp`,
`ntpsec`, `openntpd`), którego nie ruszają.

## Błędy w starszej instrukcji

- `/api/query` to **POST wykonujący zapytanie DNS**, nie GET zwracający historię.
- Prometheus przechowuje metryki; nie zawiera pełnej historii domen.
- Dashboard `14980` wymaga MySQL/MariaDB; nie odczytuje bezpośrednio CSV ani SQLite.
- Użytkownik systemowy `blocky` nie wyznacza UID kontenera; oficjalny obraz działa jako UID 100.
- Wolumen cache musi odpowiadać ścieżce `cachePath` w konfiguracji.
- `RuntimeCacheDirectory` nie jest poprawną dyrektywą systemd; właściwa to `CacheDirectory`.
- Wyłączenie DNS dla samego hosta nie jest wymagane: jego zapytania do lokalnego Blocky nie tworzą
  automatycznie pętli. Blocky ma własne zewnętrzne upstreamy i bootstrap DNS.

## Oficjalne źródła

- [Blocky: Prometheus i Grafana](https://0xerr0r.github.io/blocky/latest/prometheus_grafana/)
- [Blocky: konfiguracja queryLog](https://0xerr0r.github.io/blocky/latest/configuration/#query-logging)
- [Grafana: provisioning](https://grafana.com/docs/grafana/latest/administration/provisioning/)
- [Prometheus: instalacja](https://prometheus.io/docs/prometheus/latest/installation/)
- [MariaDB: obraz Docker](https://hub.docker.com/_/mariadb)
