# Sicherungen und Wiederherstellung

[Erste Schritte](../README.md) · [Studio betreiben](betrieb.md)

## Sicherungen extern speichern

Unter **Sicherungen → Speicherorte ändern** verbindest du bis zu zwei S3-Speicher, zum Beispiel Backblaze B2 und als unabhängige zweite Kopie Hetzner. Studio hält sich an das, was du ankreuzt:

- **Sicherung vor einem Update** und **Manuelle Sicherung** liegen auf diesem Rechner, extern oder an beiden Orten. Für jede Art legst du fest, wie viele Stände je Package bleiben. App-Exporte folgen der manuellen Sicherung.
- Die **Projektdatei** liegt immer auf diesem Rechner. Auf Wunsch kopiert Studio sie nach jedem Vorgang auf dem Server und beim Schließen des Projekts in den Speicher und behält dort die letzten zehn Stände.

Externe Sicherungen gehen direkt vom Server in den Speicher und belegen auf deinem Rechner keinen Platz. Studio kopiert zuerst bei laufender App und danach nur noch die letzten Änderungen, während sie steht. Ab der zweiten Sicherung überträgt es nur, was sich geändert hat. Ein Update beginnt erst, wenn mindestens ein Speicherort die vollständige Sicherung hat. Ist kein Ort erreichbar, läuft die App unverändert weiter.

**Einrichtung bei Backblaze.** Die Seite **Speicher verbinden** führt dich durch die Schritte. Zwei davon übersieht man leicht:

- Erhöhe unter **Caps & Alerts** die täglichen Limits. Ohne das gibt Backblaze nur 1 GB pro Tag heraus, und eine große Sicherung lässt sich im Notfall nicht zurückspielen.
- Lass den Bucket nur die letzte Version jeder Datei behalten. Sonst bezahlst du gelöschte Daten weiter.

**Verschlüsselung.** [restic](https://restic.net) verschlüsselt die Sicherungen auf dem Server mit einem zufälligen Passwort, das nur in der Projektdatei steht. Ohne Projektdatei und Projektpasswort kann sie niemand lesen, auch der Anbieter nicht. Die Projektdatei selbst verschlüsselt dein Projektpasswort. Verwende deshalb ein langes.

**Was der Server sieht.** Während einer Sicherung hat der Server den Zugang zum Speicher im Arbeitsspeicher, danach nicht mehr. Wer ihn in diesem Moment vollständig kontrolliert, könnte damit auch Sicherungen löschen. Eine zusätzliche Sicherung auf diesem Rechner schützt davor.

**Versehentlich gelöscht.** Eine externe Sicherung, die du selbst löschst, kannst du 30 Tage lang unter **Gelöscht** zurückholen. Den Zeitraum änderst du unter **Speicherorte**, auch auf „sofort endgültig löschen“.

Der Server braucht restic ab Version 0.17. Ubuntu 26.04 bringt eine passende Version mit, Studio installiert sie bei der ersten externen Sicherung.

## Eine Kopie außerhalb des Rechners anlegen

Ohne externen Speicher legst du die Kopie von Hand an:

1. Öffne **Sicherungen → Alle sichern**. Prüfe, ob für jedes installierte Package eine neue Sicherung vorliegt.
2. Wähle bei der Projektdatei **Exportieren**. Die Datei enthält das Repository samt allen Versionen, Einstellungen, Secrets, SSH-Schlüssel, Verlauf, Protokolle und den Schlüssel zu den Sicherungen. Die Daten vom VPS liegen separat.
3. Kopiere den Export und den Ordner `~/.local/share/vpsmith/backups/<projekt>/` gemeinsam an einen anderen Ort. Verwahre das Projektpasswort getrennt. Auch ein GitHub-Repository enthält nur den Package-Code.
4. Wiederhole die Sicherung regelmäßig und nach Änderungen an Versionen oder Secrets. Behalte mehrere Stände, damit versehentliche Löschungen nicht sofort alle Kopien betreffen.

Für alle Projekte auf einmal kannst du Studio mit `~/.local/bin/vpsmith stop` beenden und die Ordner `projects/` und `backups/` gemeinsam sichern. Beide liegen im [Datenverzeichnis](betrieb.md#daten-auf-dem-rechner) und sind verschlüsselt. **Kopiere `open/` nicht mit.** Dort liegen die Inhalte des geöffneten Projekts im Klartext.

Studio erstellt Sicherungen auf Anforderung sowie vor Package-Updates, vor dem Entfernen einer App mit persistenten Daten und vor dem Überschreiben vorhandener Daten beim Zurückspielen. Es gibt keinen Zeitplan. Die Übersicht erinnert an fehlende oder über sieben Tage alte Sicherungen und an einen fehlenden oder über 30 Tage alten Projektexport.

## Was eine Sicherung enthält

Eine Sicherung enthält die unter `persistent_paths` deklarierten Verzeichnisse eines Packages. Beim [n8n-Beispiel](../packages-examples/n8n-podman/module.yaml) sind das die Daten von n8n und PostgreSQL. Dateien außerhalb dieser Pfade musst du separat sichern.

Studio stoppt den Dienst kurz und prüft ihn nach dem Neustart. Fehlen die Playbooks für Stopp und Start, warnt Studio beim Anlegen einer Version vor einer Sicherung im laufenden Betrieb. Gleichzeitige Schreibzugriffe können dann zu inkonsistenten Daten führen. Scheitert der Neustart oder die Prüfung, bleibt die erstellte Sicherung erhalten. Das Ergebnis nennt den Fehler.

Pro Package bleiben je fünf Sicherungen vor Updates und fünf manuelle erhalten. Die Zahlen änderst du unter **Speicherorte**. Studio schützt zusätzlich den Stand vor einem noch nicht erfolgreichen Update und die Sicherung, die gerade zurückgespielt wird.

Manche Packages bieten einen **App-Export** an, etwa einen Datenbank-Dump. Nach dem Download ist er unverschlüsselt. Für den Import brauchst du die Werkzeuge der jeweiligen Anwendung. Studio selbst stellt Daten aus Sicherungen wieder her.

## Ein Package wiederherstellen

1. Öffne **Sicherungen** oder die Seite des Packages und wähle bei der gewünschten Sicherung **Zurückspielen**. Bei einer entfernten App wähle zuerst **… wieder installieren**.
2. Prüfe die Pfade, die damaligen Einstellungen und bei einem Versionswechsel die geänderten Dateien. **Die Wiederherstellung ersetzt den gesamten Inhalt der aufgeführten Pfade.**
3. Bestätige mit **Daten ersetzen**. Studio sichert die aktuellen Daten, spielt den gewählten Stand ein und installiert die zugehörige Version mit den damaligen Einstellungen. Auf einem neuen Server entfällt die vorherige Sicherung, solange dort noch keine Daten des Packages liegen.
4. Prüfe die Anwendung. Über **Konfiguration ändern** kannst du anschließend neuere Einstellungen erneut eintragen.

Sicherungen enthalten keine früheren Secret-Werte. Fehlen die ursprünglichen Schlüssel, stelle zuerst eine passende Projektdatei wieder her. Eine Neuinstallation aus einer Sicherung setzt die passenden Secrets voraus.

## Rechner ersetzen

Liegt die Projektdatei in einem externen Speicher, installiere Studio auf dem neuen Rechner und wähle auf der Startseite **Projekt aus externem Speicher holen**. Du brauchst die Zugangsdaten des Speichers und das Projektpasswort. Bewahre beides außerhalb des Rechners auf. Externe Sicherungen sind danach sofort wieder da.

Ohne externen Speicher gehst du so vor:

Installiere Studio auf dem neuen Rechner. Kopiere bei beendetem Studio die gesicherten Ordner `projects/` und `backups/` ins Datenverzeichnis zurück. Starte Studio und öffne das Projekt.

Hast du eine exportierte Projektdatei, kopiere `backups/<projekt>/` zurück und wähle auf der Startseite **Importieren und öffnen**. Schließe vorher ein eventuell geöffnetes Projekt. Beim bestätigten Ersetzen eines gleichnamigen Projekts verschiebt Studio dessen bisherige Datei nach `replaced/`.

Neuere Sicherungen können nach dem Entschlüsseln sichtbar werden. Bei lokalem Git brauchst du zum Wiederherstellen eine Projektdatei, die die passende Version bereits enthält.

## VPS ersetzen

Bei einem Umzug oder nach einem Serverausfall behältst du das vorhandene Projekt. Die **Übersicht** führt dich durch den Neuaufbau. Änderungen seit der letzten verfügbaren Sicherung fehlen auf dem neuen Server.

1. Läuft der bisherige Server noch, wähle **Alle sichern** und schalte ihn beim Anbieter aus. So laufen geplante Aufgaben nur einmal. Behalte ihn, bis der neue Server geprüft ist.
2. Klicke auf den Projektnamen und wähle **Neue Adresse oder neuer Server → Neuer Server**. Gib die neue Adresse ein, sieh dir den Ablauf an und bestätige ihn. Studio verwirft die alten Host-Keys und erzeugt die Cloud-init aus der installierten Core-Version.
3. Erstelle den Server mit dieser Cloud-init und wähle **Verbindung prüfen**.
4. Installiere den Core in der bisherigen Version. Spiele gleich danach seine Sicherung zurück. Beim Beispiel-Core enthält sie auch die TLS-Zertifikate von Caddy.
5. Ändere die DNS-Einträge auf die neue IP-Adresse.
6. Installiere jede App in der bisherigen Version und spiele danach ihre Daten zurück. Prüfe die Dienste, bevor du Updates installierst.

Studio prüft die benötigten Versionen lokal. Dafür muss GitHub nicht erreichbar sein. Beim Beispiel-Core sorgt der feste Bereich für untergeordnete Benutzer-IDs (`runtime_subid_start`) dafür, dass die wiederhergestellten Dateien den richtigen Containerbenutzern gehören.

**Nur die Verbindung hat sich geändert?** Wähle dort **Gleicher Server** für eine andere Adresse, einen anderen SSH-Port oder Benutzer. Studio übernimmt die Verbindung nur bei bekanntem Host-Key. Die Installationen und Sicherungen bleiben bestehen.

## Passwort oder SSH-Schlüssel ändern

Auf der Projektseite unter **Projekt-Passwort ändern** verschlüsselt Studio das aktuelle Projekt sofort neu. Ältere Exporte und Kopien, auch unter `replaced/` und `pre-update/`, bleiben mit dem alten Passwort lesbar und enthalten denselben Schlüssel für die Sicherungen. Erstelle einen neuen Export. Erneuere bei einem Datenleck auch SSH-Schlüssel und Secrets.

Mit **SSH-Schlüssel erneuern** hinterlegt Studio den neuen öffentlichen Schlüssel auf dem VPS und testet die Verbindung damit. Erst nach Erfolg wechselt das Projekt den Schlüssel und entfernt den alten Eintrag. Falls das Entfernen scheitert, zeigt das Ergebnis die manuell zu löschende Zeile in `~/.ssh/authorized_keys`. Exportiere das Projekt danach erneut.
