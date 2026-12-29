# Packages und Entwicklung

[Erste Schritte](../README.md) · [Studio betreiben](betrieb.md) · [Sicherungen](sicherungen.md)

## Ein Package erstellen

Ein VPS hat einen Core und kann mehrere Apps ausführen. Unter **Packages** kannst du ein Beispiel übernehmen oder ein eigenes Package anlegen. Studio legt die Dateien unter `packages/<id>/` im Git-Repository des Projekts ab. Die Beispiele im Quellcode bleiben unverändert.

| Datei | Aufgabe |
| --- | --- |
| `module.yaml` | Definiert Typ, Version, Eingaben, Secrets und persistente Pfade. |
| `ansible/apply.yml` | Richtet das Package ein oder aktualisiert es. |
| `ansible/validate.yml` | Prüft den installierten Stand. |
| `cloud-init.yaml.j2` | Richtet den SSH-Zugang und das Basissystem ein. Pflicht für den Core. |
| `ansible/remove.yml` | Entfernt die App. Pflicht für Apps. |
| `ansible/stop.yml` und `ansible/start.yml` | Halten den Dienst für Sicherungen und Wiederherstellungen an und starten ihn wieder. |
| `ansible/backup.yml` | Erzeugt einen optionalen App-Export. Deklariere dazu `backup_artifact_paths`. |

Das [Core-Beispiel](../packages-examples/core-ubuntu26-podman/README.md) beschreibt den Laufzeitbenutzer, die Podman-Netzwerke und die Einbindung in Caddy. Das [n8n-Manifest](../packages-examples/n8n-podman/module.yaml) zeigt, wie eine App den Core auswählt, Secrets erzeugen lässt und persistenten Speicher deklariert. Die [n8n-Prüfung](../packages-examples/n8n-podman/ansible/validate.yml) testet unter anderem die Erreichbarkeit von PostgreSQL, den Health-Endpunkt und den Zugriffsschutz.

Einem Textfeld unter `inputs` und einem Secret mit `source: user` kannst du in `module.yaml` ein `pattern` geben. Der ganze eingegebene Wert muss zu diesem regulären Ausdruck (Python) passen, sonst weist Studio das Formular zurück, bevor sich auf dem Server etwas ändert. Beim Core gilt das schon vor der Cloud-init. Beschreibe die erlaubten Werte in `help` und prüfe sie trotzdem auch in `apply.yml`.

```yaml
  - id: base_domain
    type: string
    required: true
    pattern: '(?:[a-z0-9-]+\.)+[a-z]{2,63}'
    help: DNS domain in lowercase letters, for example example.org.
```

Die Werte der Secrets gehören dem Package, das sie deklariert. Zwei Packages dürfen dieselbe ID verwenden, etwa `postgres_password`, und bekommen trotzdem eigene Werte. Soll eine App das Secret einer anderen kennen, deklariere es mit `source: user` und trage denselben Wert ein.

**Prüfe fremde Packages, bevor du eine Version anlegst.** Ihre Playbooks laufen mit administrativen Rechten und ohne Sandbox. Symbolische Links müssen relativ sein und im Package bleiben. Studio lehnt Änderungen durch Git-Hooks beim Anlegen einer Version ab, die über die angekündigte Versionsänderung hinausgehen. Beim Auschecken einer Version dürfen Git-Exportattribute weder Dateien auslassen noch Inhalte oder Ausführungsrechte ändern.

## Studio aus dem Quellcode starten

Verwende Python ab 3.12, eine virtuelle Umgebung und GNU Make. Für die Systemwerkzeuge brauchst du Git, OpenSSH, `age`, `age-keygen`, `tar`, `zstd`, `restic`, `rclone`, `script` und für GitHub zusätzlich `gh`. Führe die Befehle im Stammverzeichnis des Klons aus.

```sh
python3 -m venv .venv
. .venv/bin/activate
make setup
make run
```

`make setup` installiert die Python-Abhängigkeiten einschließlich Ansible und Testwerkzeugen sowie die Collection aus [requirements.yml](../requirements.yml) unter `.ansible/collections/`. Die Versionen der Laufzeitabhängigkeiten stehen in [constraints.txt](../constraints.txt).

`make run` startet Flask ohne Reloader auf `127.0.0.1:8080` und speichert Projektdaten in `.vpsmith/` im Klon. Öffne den ausgegebenen Zugangslink. Verwende pro Datenverzeichnis nur einen Studio-Prozess. Zum Testen des Installers mit einem ungetaggten Checkout gibt es `bash deploy/vpsmith install --dev`.

## Texte der Oberfläche

Die Templates und Views unter `src/vpsmith/studio/` enthalten die deutschen Texte in `_("…")`. Die englischen stehen in `src/vpsmith/studio/en.json`. Die Meldungen aus `src/vpsmith/platform/` und die Fehler der Views sind im Code, in den Protokollen und im Verlauf Englisch. Ihre deutschen Texte stehen in `src/vpsmith/studio/de.json`, mit `{0}` und `{1}` für die Werte. Ein Test meldet in beiden Dateien fehlende und überflüssige Einträge. Immer Englisch bleiben die Ausgaben der Playbooks und die Fehler in einer `module.yaml`.

## Tests

| Befehl | Umfang |
| --- | --- |
| `make verify` | Architekturregeln, Kompilierung, Ruff sowie Unit-, Vertrags-, HTTP- und Architekturtests |
| `make integration` | Zusammenspiel mit Systemwerkzeugen, SSH, Installation und [älteren Dateiformaten](../tests/fixtures/compat/README.md) |
| `make e2e` | [Abnahmetests](../tests/acceptance/test_release.py) für Projektdateien, Versionen, Updates, Wiederherstellung und Serverwechsel |
| `make release-verify` | Führt `verify`, `integration` und `e2e` nacheinander aus. |

Für die Integrationstests brauchst du zusätzlich `sshd` und `prlimit`. Der Archivtest erfordert ein normales Benutzerkonto mit passwortlosem `sudo`. Er überträgt ein synthetisches Archiv von 544 MiB und begrenzt beide Python-Prozesse auf jeweils 512 MiB. Der Installationstest kann Abhängigkeiten herunterladen.

Die Abnahmetests verwenden echtes Git, `age`, `tar` und `zstd`, simulieren jedoch die Ansible-Ausführung. Teste Cloud-init und die Playbooks separat auf einem frischen Test-VPS. Für einen Wiederherstellungstest verwende eine Kopie von `projects/` und `backups/` in einem eigenen Datenverzeichnis. Setze vor jeder Serveraktion das Ziel der Kopie auf den Test-VPS.

## Laufzeit und Fehlersuche

- **Zugriff.** `python -m vpsmith` startet Waitress auf der Loopback-Adresse. Studio akzeptiert die lokalen Hostnamen und Adressen einschließlich `vpsmith.localhost`. Weitere Namen lassen sich mit `VPSMITH_ALLOWED_HOSTS` zulassen. Der Zugangslink setzt ein an den Host gebundenes Cookie. Mit `VPSMITH_ACCESS_FILE` schreibt Studio den Zugang in eine Datei mit Modus `0600`.
- **Beenden.** Beim ersten SIGINT oder SIGTERM wartet Studio auf den laufenden Vorgang, verschlüsselt das Projekt und entfernt die entschlüsselte Arbeitskopie. Ein zweites Signal bricht den Vorgang ab. Bereits ausgeführte Serveränderungen bleiben bestehen. Scheitert das Verschlüsseln oder Entfernen, beendet sich `python -m vpsmith` mit Status 1. Nach einem harten Abbruch beachte die [Hinweise zur Arbeitskopie](betrieb.md#daten-auf-dem-rechner).
- **Ansible.** Studio übergibt Eingaben und Secrets als `!unsafe`, damit Ansible sie als Daten behandelt. Es legt Host-Key-Prüfung, Inventar und temporäres Controller-Verzeichnis selbst fest. Temporäre Controller-Dateien bleiben im geöffneten Projekt.
- **Protokolle.** Die Live-Ansicht hält bis zu 1 MiB vor. Das bereinigte Protokoll liegt als Download im Projekt. Bei Zeilen über 64 KiB zeigt die Oberfläche nur die ersten und letzten 16 KiB. Zeilen über 16 MiB ersetzt Studio auch im Protokoll durch einen Hinweis. Scheitert die Ausgabeverarbeitung, stoppt Studio die Prozessgruppe. Prüfe danach den Zustand des Servers.
- **Projektimport.** Behandle fremde Projektdateien wie fremden Code. Studio prüft unter anderem Linkziele, Git-Hooks, Konfigurationsschlüssel und die Herkunft des Git-Repositorys. Prüfe die enthaltenen Playbooks selbst.
