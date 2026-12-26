# Sicherungen und Wiederherstellung

[Erste Schritte](../README.md) · [Studio betreiben](betrieb.md)

## Eine Kopie außerhalb des Rechners anlegen

1. Öffne **Sicherungen → Alle sichern**. Prüfe, ob für jedes installierte Package eine neue Sicherung vorliegt.
2. Wähle bei der Projektdatei **Exportieren**. Die Datei enthält das Repository samt allen Versionen, Einstellungen, Secrets, SSH-Schlüssel, Verlauf, Protokolle und den Schlüssel zu den Sicherungen. Die Daten vom VPS liegen separat.
3. Kopiere den Export und den Ordner `~/.local/share/vpsmith/backups/<projekt>/` gemeinsam an einen anderen Ort. Verwahre das Projektpasswort getrennt. Auch ein GitHub-Repository enthält nur den Package-Code.
4. Wiederhole die Sicherung regelmäßig und nach Änderungen an Versionen oder Secrets. Behalte mehrere Stände, damit versehentliche Löschungen nicht sofort alle Kopien betreffen.

Für alle Projekte auf einmal kannst du Studio mit `~/.local/bin/vpsmith stop` beenden und die Ordner `projects/` und `backups/` gemeinsam sichern. Beide liegen im [Datenverzeichnis](betrieb.md#daten-auf-dem-rechner) und sind verschlüsselt. **Kopiere `open/` nicht mit.** Dort liegen die Inhalte des geöffneten Projekts im Klartext.

Studio erstellt Sicherungen auf Anforderung sowie vor Package-Updates, vor dem Entfernen einer App mit persistenten Daten und vor dem Überschreiben vorhandener Daten beim Zurückspielen. Es gibt keinen Zeitplan. Die Übersicht erinnert an fehlende oder über sieben Tage alte Sicherungen und an einen fehlenden oder über 30 Tage alten Projektexport.

## Was eine Sicherung enthält

Eine Sicherung enthält die unter `persistent_paths` deklarierten Verzeichnisse eines Packages. Beim [n8n-Beispiel](../packages-examples/n8n-podman/module.yaml) sind das die Daten von n8n und PostgreSQL. Dateien außerhalb dieser Pfade musst du separat sichern.

Studio stoppt den Dienst kurz und prüft ihn nach dem Neustart. Fehlen die Playbooks für Stopp und Start, warnt Studio beim Anlegen einer Version vor einer Sicherung im laufenden Betrieb. Gleichzeitige Schreibzugriffe können dann zu inkonsistenten Daten führen. Scheitert der Neustart oder die Prüfung, bleibt die erstellte Sicherung erhalten. Das Ergebnis nennt den Fehler.

Pro Package bleiben die fünf neuesten Sicherungen erhalten. Studio schützt zusätzlich den Stand vor einem noch nicht erfolgreichen Update und die Sicherung, die gerade zurückgespielt wird.

Manche Packages bieten einen **App-Export** an, etwa einen Datenbank-Dump. Nach dem Download ist er unverschlüsselt. Für den Import brauchst du die Werkzeuge der jeweiligen Anwendung. Studio selbst stellt Daten aus Sicherungen wieder her.

## Ein Package wiederherstellen

1. Öffne **Sicherungen** oder die Seite des Packages und wähle bei der gewünschten Sicherung **Zurückspielen**. Bei einer entfernten App wähle zuerst **… wieder installieren**.
2. Prüfe die Pfade, die damaligen Einstellungen und bei einem Versionswechsel die geänderten Dateien. **Die Wiederherstellung ersetzt den gesamten Inhalt der aufgeführten Pfade.**
3. Bestätige mit **Daten ersetzen**. Studio sichert die aktuellen Daten, spielt den gewählten Stand ein und installiert die zugehörige Version mit den damaligen Einstellungen. Auf einem neuen Server entfällt die vorherige Sicherung, solange dort noch keine Daten des Packages liegen.
4. Prüfe die Anwendung. Über **Konfiguration ändern** kannst du anschließend neuere Einstellungen erneut eintragen.

Sicherungen enthalten keine früheren Secret-Werte. Fehlen die ursprünglichen Schlüssel, stelle zuerst eine passende Projektdatei wieder her. Eine Neuinstallation aus einer Sicherung setzt die passenden Secrets voraus.

## Rechner ersetzen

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
