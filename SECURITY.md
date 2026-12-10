# Polityka bezpieczeństwa

## Jak zgłosić podatność

Nie publikuj szczegółów podatności w publicznym issue, dopóki nie ma ustalonego
prywatnego kanału zgłoszeń.

Najpierw użyj mechanizmu **Private vulnerability reporting** repozytorium:

- <https://github.com/stainleSSStar/BlockySetup/security/advisories/new>

Zgłoszenie powinno zawierać:

- na czym polega problem i jak go odtworzyć,
- jaki jest oczekiwany efekt, a jaki rzeczywisty,
- wersję skryptów, systemu operacyjnego i Dockera, na których problem występuje.

Kanał advisory działa tylko wtedy, gdy w repozytorium włączono
**Settings → Security → Advisory access → Private vulnerability reporting**.
Jeśli formularz zwraca błąd, oznacza to, że ta opcja nie jest jeszcze
skonfigurowana — musi ją włączyć administrator repozytorium. Prywatny adres
e-mail do zgłoszeń również powinien zostać skonfigurowany w tych ustawieniach;
ten plik go nie publikuje.

Jeśli nie da się skorzystać z formularza advisory, zgłoś problem jako issue
repozytorium z wyraźnym oznaczeniem `[SECURITY]` w tytule, ale podaj w nim
tylko ogólny opis — szczegóły przekaż dopiero po ustaleniu prywatnego
kanału. Zgłoszenie może zostać przekształcone w advisory, gdy kanał
zostanie skonfigurowany.

## Czego nie zgłaszać jako luki

Poniższe kwestie są decyzjami konfiguracyjnymi lub ulepszeniami, a nie
podatnościami w kodzie:

- brak limitów pamięci, CPU albo dysku dla kontenerów — to konfiguracja
  wdrożenia, którą operator dobiera do swoich zasobów,
- propozycje dodatkowych zabezpieczeń, porządków w skryptach i refaktorów —
  otwórz zwykłe issue albo prośbę o zmianę,
- używanie zmiennych tagów obrazów kontenerów (np. `latest`) zamiast
  przypiętych wersji — to świadomy wybór operatora,
- podatności w zależnościach zewnętrznych (Docker, Blocky, biblioteki
  systemowe) — zgłaszaj je do autorów danego projektu,
- literówki, formatowanie i inne problemy dokumentacji,
- braki w obsłudze nietypowych środowisk oraz pytania o sposób użycia.

## Czas odpowiedzi

Projekt jest utrzymywany przez jedną osobę, więc odpowiedź na zgłoszenie może
zająć czas.
