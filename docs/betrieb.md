# Studio betreiben

[Installation und erstes Projekt](../README.md) · [Sicherungen](sicherungen.md) · [Entwicklung](entwicklung.md)

## Starten und beenden

Studio läuft unter deinem Benutzerkonto und startet nur auf Anfrage. Der Installer richtet dafür auch einen Desktop-Eintrag ein.

| Befehl | Wirkung |
| --- | --- |
| `~/.local/bin/vpsmith start` | Startet Studio und gibt den Zugangslink aus. |
| `~/.local/bin/vpsmith status` | Zeigt Version, Datenpfad, verfügbaren Rollback und bei laufendem Studio den Zugangslink. |
| `~/.local/bin/vpsmith logs` | Zeigt die letzten 200 Zeilen des Studio-Protokolls. |
| `~/.local/bin/vpsmith stop` | Wartet auf den laufenden Vorgang, verschlüsselt das offene Projekt und entfernt dessen Arbeitskopie. |

Studio lauscht auf `127.0.0.1:8080`. Einen anderen Port wählst du bei der Installation, etwa mit `VPSMITH_PORT=8090 bash deploy/vpsmith install`. Ist der Port belegt, bricht der Start ab.

Der Browser öffnet `vpsmith.localhost` mit einem einmaligen Startticket. Der Link aus dem Terminal gewährt Zugriff bis zum nächsten Stopp. Halte ihn privat, auch in Screenshots und Fehlerberichten.

**Das Schließen des Browserfensters lässt Studio und das Projekt offen.** Wähle **Projekt schließen**, um ein anderes Projekt zu öffnen, oder beende Studio mit `stop`.

## Package-Quelle

Beim Anlegen eines Projekts wählst du einmalig, wo Studio den Package-Code versioniert. In beiden Fällen liegt das Git-Arbeitsverzeichnis unter `repo/` im Projekt. Studio speichert Secret-Werte getrennt vom Package-Code. Trage Passwörter deshalb als Secrets ein und schreibe sie nie direkt in eine Package-Datei.

- **Lokales Git** legt ein Repository ohne Remote an. Jeder Speichervorgang erzeugt einen lokalen Commit. Sichere die Projektdatei auch außerhalb des Rechners, damit du die Historie und die Freigabe-Tags behältst.
- **GitHub** klont ein bestehendes privates Repository. Verwende ein eigenes Repository für die Packages und einen Fine-grained Personal Access Token mit Lese- und Schreibzugriff auf die Repository-Inhalte. Studio übergibt den Token über `GH_TOKEN` an die benötigten Prozesse. Beim Speichern erstellt Studio einen Commit und versucht, ihn zu pushen.

Hat GitHub inzwischen neuere Commits, bleibt dein Commit lokal. Unter **Packages** kannst du deine Commits auf den GitHub-Stand setzen oder die lokale Arbeit als Patch herunterladen und den GitHub-Stand übernehmen. Die zweite Option verwirft die lokalen Commits. Studio führt die beiden Stände nur auf deine Anweisung zusammen.

## Freigeben und installieren

1. **Speichern** schreibt den Entwurf in Git.
2. **Freigabe planen** zeigt die Version und den Diff. Mit deiner Bestätigung legt Studio einen festen Git-Tag an.
3. **Plan prüfen** zeigt vor dem Anwenden die Änderungen gegenüber der installierten Version, die Eingaben, die betroffenen Daten und den Rückweg. Prüfe den Plan, bevor du ihn bestätigst.

Bei GitHub prüft Studio den Tag einer neuen Version vor der Installation gegen das Remote. Beim ersten Verbinden kann Studio vorhandene Tags übernehmen. Später extern angelegte Tags gelten nicht automatisch als Freigaben.

Die installierte Version, ihre Vorgängerversion und die Freigabe eines Sicherheitspunkts prüft Studio lokal gegen den gespeicherten Commit. So kannst du sie auch bei ausgefallenem GitHub wieder anwenden. Ein fehlerhafter oder gelöschter Entwurf verhindert weder die Prüfung noch die Sicherung der installierten Version.

## SSH und Cloud-init

Der Beispiel-Core verwendet den SSH-Benutzer `vpsmith` auf Port 22. Lass das SFTP-Subsystem von OpenSSH aktiviert. Studio benötigt es für Dateiübertragungen. Nach **Verbinden & prüfen** kannst du unter **Einstellungen** den SSH-Host-Key mit dem Fingerabdruck in der Konsole des Anbieters vergleichen.

**Bestehenden VPS verbinden** ist für Server vorgesehen, die VPSmith bereits per Cloud-init eingerichtet hat. Hinterlege den angezeigten öffentlichen Schlüssel beim SSH-Benutzer, prüfe die Verbindung und hole vor dem ersten Anwenden die Secrets aus dem Bestand zurück. Neu erzeugte Schlüssel können vorhandene Daten unlesbar machen. Für den Umzug eines bestehenden Projekts nutze [Ziel neu setzen](sicherungen.md#vps-ersetzen).

## Daten auf dem Rechner

Die folgenden Pfade gelten bei einer Installation mit den Standardeinstellungen. Bei gesetztem `XDG_DATA_HOME` ersetzt dessen Wert `~/.local/share`, bei `XDG_STATE_HOME` entsprechend `~/.local/state`. Ein Update übernimmt die Einstellungen der Installation.

| Pfad | Inhalt |
| --- | --- |
| `~/.local/share/vpsmith/projects/` | Verschlüsselte Projektdateien mit der Endung `.vpsmith.age` |
| `~/.local/share/vpsmith/backups/` | Sicherheitspunkte und App-Exporte je Projekt |
| `~/.local/share/vpsmith/open/` | Entschlüsselte Arbeitskopie des offenen Projekts |
| `~/.local/share/vpsmith/replaced/` | Beim Import ersetzte Projektdateien |
| `~/.local/share/vpsmith/pre-update/` | Projektdateien vom Stand vor dem Studio-Update |
| `~/.local/share/vpsmith-app/` | Installierte Versionen mit eigener Python-Umgebung |
| `~/.local/state/vpsmith/studio.log` | Studio-Protokoll |

**Nach einem abgebrochenen Stopp** kann unter `open/` eine unverschlüsselte Arbeitskopie mit neueren Änderungen liegen. Bis zur Klärung blockiert Studio alle Projekte, Updates und Rollbacks. Starte Studio und wähle mit deinem Projektpasswort **Versiegeln und öffnen**. Beim Verwerfen gehen alle noch ungesicherten Änderungen verloren.

Läuft dein Rechner selbst in einem Container, beende Studio vor dem Stoppen des Containers. Nach einem Neuaufbau installiert `start` fehlende Systempakete bei Bedarf mit `sudo` nach.

## Studio aktualisieren

Wechsle im ursprünglichen Klon zum gewünschten Release-Tag. Das Beispiel aktualisiert eine ältere Installation auf `v1.4.2`.

```sh
cd VPSmith
git fetch --tags
git switch --detach v1.4.2
bash deploy/vpsmith update
```

Der Checkout muss sauber sein und der Tag zur Version in `pyproject.toml` passen. Studio installiert die neue Version parallel, wartet auf laufende Vorgänge, schließt das Projekt und kopiert die verschlüsselten Projektdateien nach `pre-update/`. Erst dann wechselt die Version. Lief Studio zuvor, startet es erneut.

### Zur vorigen Version zurückkehren

Prüfe mit `~/.local/bin/vpsmith status`, ob ein Rollback verfügbar ist. Ältere Versionen können neuere Projektformate unter Umständen nicht öffnen. Der folgende Befehl setzt deshalb **Studio und alle lokalen Projektdateien** auf den Stand vor dem Update zurück.

```sh
~/.local/bin/vpsmith rollback --discard-changes-since-update
```

Spätere Projektstände landen in `pre-update/discarded/`. Änderungen auf dem VPS bleiben bestehen. Für die Wiederherstellung von App-Daten nutze einen [Sicherheitspunkt](sicherungen.md#ein-package-wiederherstellen).

## Studio entfernen

`~/.local/bin/vpsmith uninstall` entfernt Studio und behält die Projektdaten und gemeinsam genutzten Systempakete. Nach einer Neuinstallation findest du die Projekte wieder.

`~/.local/bin/vpsmith purge --delete-all-data` löscht zusätzlich **alle lokalen VPSmith-Daten**. Externe Kopien, GitHub-Repositories, Tokens und verwaltete Server bleiben erhalten. Die gelöschten Dateien werden nicht sicher überschrieben.
