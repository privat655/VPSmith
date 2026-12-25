# VPSmith

Mit VPSmith richtest du einen VPS ein, aktualisierst Apps und stellst sie samt Daten auf einem neuen Server wieder her. Die Weboberfläche läuft lokal und steuert den VPS mit Ansible über SSH.

Pro Server verwaltet VPSmith Studio ein verschlüsseltes Projekt. Änderungen an Packages speicherst du in Git. Erst wenn du eine Version freigibst und den Installationsplan bestätigst, wendet Studio sie auf dem Server an.

## Studio installieren

Installiere Studio auf deinem Rechner mit **Ubuntu 26.04 LTS (amd64)**. Du brauchst Git, Internetzugang und ein normales Benutzerkonto mit `sudo`.

```sh
git clone --branch v1.4.2 https://github.com/privat655/VPSmith.git
cd VPSmith
bash deploy/vpsmith install
~/.local/bin/vpsmith start
```

Öffne den Link aus dem Terminal auf demselben Rechner, falls der Browser nicht automatisch startet. Mit `~/.local/bin/vpsmith stop` beendest du Studio und verschlüsselst das offene Projekt wieder.

## n8n auf einem neuen VPS installieren

Der [Core](packages-examples/core-ubuntu26-podman/) richtet Rootless Podman, Caddy und Authelia ein. Das [n8n-Package](packages-examples/n8n-podman/) installiert n8n mit PostgreSQL. Ersetze `example.org` durch deine Domain.

1. Lege ein Projekt an und wähle **Lokales Git verwenden**. Die [Package-Quelle](docs/betrieb.md#package-quelle) legst du einmal pro Projekt fest.
2. Wähle unter **Core aus Beispielen übernehmen** das Beispiel **Ubuntu 26.04 + Podman**. Klicke im Editor auf **Freigabe planen** und bestätige die Version.
3. Trage unter **Einrichtung** das Ziel `vps.example.org` und die Basisdomain `example.org` ein. Erstelle beim Anbieter einen VPS mit Ubuntu 26.04 (amd64) und der von Studio erzeugten Cloud-init.
4. Lege für `vps.example.org`, `auth.example.org` und `n8n.example.org` je einen A-Record mit der IPv4-Adresse des VPS an. Erlaube beim Anbieter SSH (TCP 22) von deinem Rechner sowie HTTP und HTTPS (TCP 80 und 443).
5. Wähle **Verbinden & prüfen**. Wende anschließend den Core über die **Übersicht** an.
6. Übernimm unter **Packages** das Beispiel **n8n**, gib die Version frei und wende sie mit dem Hostnamen `n8n.example.org` an.

Öffne `https://n8n.example.org`. Melde dich zuerst bei Authelia an, um zu n8n zu gelangen.

## Daten sichern

Die **Projektdatei** enthält Git-Verlauf, SSH-Schlüssel, Secrets und den Schlüssel für die Backups. Die **Sicherheitspunkte** enthalten die Daten der einzelnen Packages. Für eine Wiederherstellung brauchst du beides und das Projektpasswort.

Wähle unter **Sicherungen** zuerst **Alle sichern** und dann **Projektdatei exportieren**. Kopiere den Export und `~/.local/share/vpsmith/backups/` auf einen anderen Datenträger. Verwahre das Passwort getrennt.

## Dokumentation

- [Sicherungen und Wiederherstellung](docs/sicherungen.md)
- [Studio betreiben und aktualisieren](docs/betrieb.md)
- [Eigene Packages, Entwicklung und Tests](docs/entwicklung.md)
