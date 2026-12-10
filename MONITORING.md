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

Hasła i konfiguracja produkcyjna powstają poza checkoutem repozytorium.
Ponowna instalacja zachowuje hasła oraz wolumeny. Zmiana `GF_SECURITY_ADMIN_PASSWORD` w env nie resetuje
hasła już istniejącego użytkownika w bazie Grafany.

## API i metryki Blocky

`ports.http` jest domyślnie związany z `127.0.0.1:4000`. REST API Blocky nie ma autoryzacji, więc
wystawienie go w LAN pozwalałoby każdemu hostowi wyłączyć blokowanie lub wyczyścić cache.
Prometheus zbiera metryki z `127.0.0.1:4000`, a healthcheck obrazu sprawdza wyłącznie port DNS 53 —
oba działają niezależnie od tego ustawienia. Profiler Go (`pprof`) jest wyłączony; wymaga Blocky ≥ v0.36.

Na istniejącym serwerze skrypty **nie zmieniają** powiązania API, dopóki nie podasz `--bind-api-local`
(`install.sh` lub `migrate.sh`). Aby wrócić do dostępu z LAN: `ports.http: 4000` w aktywnej konfiguracji.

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
`update-docker-engine.sh` kontroli nie wykonuje (opis: „Synchronizacja czasu” w README).
Wszystkie tryby zapisu (`install.sh`, `migrate.sh --apply`, `update.sh` bez `--check`,
`restore.sh`) doinstalowują też pakiety `dbus` i `systemd-timesyncd`, gdy na hoście ich
brakuje, i włączają NTP na stałe — chyba że zegar pilnuje już inny demon (`chrony`, `ntp`,
`ntpsec`), którego nie ruszają.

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
