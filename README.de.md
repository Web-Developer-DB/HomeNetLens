# HomeNetLens für Ubuntu und Windows

[English guide](README.md) · [Neu in 3.1.1](docs/releases/v3.1.1.md)

Unter **Ubuntu 24.04 oder 26.04 LTS** mache die AppImage ausführbar und öffne sie. Wenn FUSE fehlt, kannst du sie mit `--appimage-extract-and-run` starten. Unter **Windows 11 x64** öffnest du die portable EXE per Doppelklick. Beide Pakete bringen die Python-Laufzeit mit.

Windows speichert Sprache, Einstellungen und Messverlauf unter `%LOCALAPPDATA%\HomeNetLens`. Wenn du die EXE verschiebst, bleiben die Daten im Benutzerprofil. Ubuntu verwendet weiterhin `~/.local/share/netzdiagnose/`.

[Pakete bauen und prüfen](packaging/README.md)

Beim ersten Start ist Englisch eingestellt. Wähle **Settings → Language → Deutsch → Apply and restart**. Die App startet auf Deutsch neu und merkt sich die Auswahl. Speichere vorher Änderungen am gebuchten Download. Deine Messungen und gespeicherten Server bleiben erhalten.

![Netzplan mit erfolgreicher LAN-Messung und 50 von 50 Antworten](docs/screenshots/network-map-de.png)

*Alle Abbildungen zeigen simulierte Messungen.*

## Ergebnisse unter Windows verstehen

Ab Version 3.1.0 öffnet die Windows-App nach einem Test im Netzplan die Auswertung. Auch ältere Messungen lassen sich über **Verlauf → Öffnen** auswerten. Unter **Details → Messwerte** erklärt das Symbol **ⓘ** den jeweiligen Wert. Mit **Ergebnis erklären** kehrst du zur Auswertung zurück.

**Bestätigt** bezeichnet eine direkte Beobachtung während des Tests. **Wahrscheinlich** kennzeichnet eine mögliche Erklärung mit passenden Hinweisen. **Unklar** bedeutet, dass die vorhandenen Daten keine eindeutige Einschätzung zulassen. Fehlende Ping-Antworten allein belegen zum Beispiel keine Störung beim Anbieter.

Für den automatischen Vergleich sucht die App lokal nach dem letzten früheren, gültigen Test mit passendem Messort, Adapter, Netzwerk und Testumfang. Antworten werden nur bei gleicher Anzahl von Pings, gleichen Zielen und gleichem Zeitlimit verglichen. Für den Download müssen auch die erfolgreichen Server und die IP-Version übereinstimmen. Fehlen passende Daten, bleiben die Werte im Verlauf einzeln verfügbar.

Die drei festen Internetziele bekommen unter Windows je Ping bis zu zwei Sekunden Zeit. Bei wiederholten Zeitüberschreitungen kann die Messung entsprechend länger dauern. Die Auswertung selbst löst keine weiteren Netzwerkanfragen aus und ändert gespeicherte Messungen nicht.

## Erreichbarkeit von Referenzservern

Ab 3.1.1 wird vor dem Download eine kleine HTTPS-Anfrage über den ausgewählten Adapter ausgeführt. Nur erreichbare und geeignete Referenzen erhalten einen vollständigen Downloadtest. Fehlgeschlagene Versuche werden separat unter **Details → Referenzserver** angezeigt; nur gültige Messwerte fließen in den Median ein. Für Internet-Ping-Ziele gibt es eine Vorprüfung mit drei Pings. Antwortet ein Ziel dabei nicht, bleibt sein Messwert offen. Der Router wird unabhängig geprüft.

## Das Notebook für einen Einsatz vorbereiten

Die Windows-Ausgabe bringt die iPerf-Clients bereits mit. In **Einstellungen → Werkzeuge** siehst du, ob sie verfügbar sind. Der Zugriff auf WLAN-Details hängt von Windows und den Standortberechtigungen ab.

Unter Ubuntu gehst du so vor.

1. Öffne **Einstellungen → Werkzeuge**, solange du eine Internetverbindung hast. Die Liste zeigt für jede Messfunktion **Bereit** oder **Fehlt**.
2. Klicke auf **Fehlende installieren**. Bestätige die Installation im Ubuntu-Systemdialog. Ubuntu lädt die fehlenden Pakete und ihre Abhängigkeiten aus den eingerichteten Paketquellen.
3. Sobald alle Werkzeuge bereit sind, schließe das Fenster. Die App erkennt die Netzwerkanschlüsse erneut. Die lokalen Tests kannst du auch an einem Anschluss ohne Internet verwenden.

**Automatische Prüfung**  
Die Ubuntu-Ausgabe prüft beim Start die Grundwerkzeuge für Netzwerkerkennung und Ping. Vor jeder Messung prüft sie die Werkzeuge, die für diesen Test gebraucht werden. Nach erfolgreicher Installation läuft der gewählte Test weiter. Fehlen nur Zusatzwerte für LAN oder WLAN, kannst du auch **Ohne Zusatzwerte messen** wählen.

Die App verwendet die Ubuntu-Pakete `iproute2`, `iputils-ping`, `ethtool`, `iw`, `curl`, `iperf` und `iperf3`. Ein vorhandenes `iperf2` wird ebenfalls erkannt. Falls verfügbar, nutzt die App zusätzlich `nmcli` für die Routeradresse aus DHCP. Sie installiert keinen Netzwerkmanager.

**Wenn die Installation scheitert**  
Prüfe die Internetverbindung und warte, bis andere Softwareupdates beendet sind. Öffne dann erneut **Einstellungen → Werkzeuge**. Ohne grafische Berechtigungsabfrage zeigt die App den passenden Terminalbefehl an. Beim Start aus dem Quellcode prüft die App zusätzlich die Oberfläche (Tkinter und Pillow).

## Eine Stelle im Haus prüfen

1. Ersetze **Mein Messort** durch einen Ortsnamen wie **Büro**. Der Pfeil öffnet die Liste bisheriger Messorte.
2. Wähle **WLAN** oder **LAN**. Mit dem Kreispfeil oder **F5** kannst du nach dem Umstecken die Adapter erneut erkennen. Bei mehreren passenden Adaptern öffnet die App die **Erweiterte Diagnose**. Wähle dort den gewünschten Anschluss aus.
3. Starte die **Schnelldiagnose**. Sie prüft den Adapter und sendet Pings an die verfügbaren Router- und Internetziele. Mit **Download mitmessen** kannst du zusätzlich die Geschwindigkeit messen. Für eine rein lokale Messung wähle **Nur Heimnetz**.
4. Im Netzplan steht, ob Router und Internet antworten. Grau bedeutet ungeprüft oder offen. Orange markiert eine Auffälligkeit. Unter **Technische Details** findest du die einzelnen Ergebnisse für IPv4 und IPv6, den Ping-Verlauf und die Rohdaten.
5. Wiederhole die Messung mit dem anderen Adapter und demselben Ortsnamen und Testmodus. **Mit LAN vergleichen** oder **Mit WLAN vergleichen** öffnet die zuletzt gespeicherte passende Gegenprobe. Ohne passenden Eintrag kannst du im **Verlauf** selbst mehrere Messungen mit Strg und Klick auswählen. Für eine Gegenprobe direkt am Router verwende einen eigenen Messort und vergleiche die Einträge manuell.

![Schwaches WLAN-Signal mit Empfehlung für eine Gegenprobe](docs/screenshots/weak-wifi-de.png)

## Erweiterte Testoptionen und Einstellungen

[Erweiterte Diagnose ansehen](docs/screenshots/advanced-de.png) · [Einstellungen ansehen](docs/screenshots/settings-de.png)

Über **Diagnose → Erweiterte Testoptionen** gelangst du zur **Erweiterten Diagnose**. Hier kannst du einen Adapter auswählen, die Routeradresse eintragen, die Anzahl der Pings ändern und alle sechs Messarten aufrufen. **Virtuelle Adapter** und **Routendetails** lassen sich einblenden. Starte die Messung direkt hier oder gehe mit **Zurück zum Netzplan** zur Übersicht. Beide Ansichten verwenden dieselbe Auswahl.

Für einen einzelnen Download wählst du **Download mitmessen** oder **Mit Internet-Download** und dann **Server für diesen Test → Übernehmen**. Nach dem nächsten abgeschlossenen Downloadtest gilt wieder der Standard. Mit **Standard verwenden** kannst du die einmalige Auswahl vorher zurücknehmen.

Über das Zahnrad **Einstellungen** rechts oben öffnest du die dauerhaften Vorgaben. Trage unter **Gebuchter Download** die Geschwindigkeit deines Tarifs in Mbit/s ein und klicke auf **Speichern**. Der Ausgangswert ist 20 Mbit/s. Unter **Server verwalten** wählst du deine bevorzugten Server, die Zahl der Durchläufe und die automatische Wiederholung. Klicke anschließend auf **Standard speichern**.

## Geschwindigkeit zur FRITZ!Box messen

Für diesen Test reicht ein Notebook, wenn deine FRITZ!Box einen eingebauten iPerf-Messpunkt anbietet. Die App sendet zehn Sekunden lang Daten an die Box. Die Geschwindigkeit gilt für die Richtung **Notebook → FRITZ!Box**. Der Internetanschluss bleibt dabei außen vor.

1. Öffne die Benutzeroberfläche deiner FRITZ!Box. Wähle **Hilfe und Info → FRITZ!Box Support → Durchsatzmessungen**.
2. Aktiviere den **Messpunkt für einen Iperf-Client im Heimnetz** auf Port **4711** und übernimm die Einstellung. Die Option für den Zugriff aus dem Internet bleibt aus. Den zusätzlichen UDP-Messpunkt auf Port 4712 brauchst du für diesen Test nicht.
3. Wähle in der App **LAN** oder **WLAN** und **FRITZ!Box messen**. Prüfe die angezeigte Adresse. Falls deine Box eine andere Adresse hat, trage sie unter **Erweiterte Testoptionen → Router-IPv4 (optional)** ein.
4. Klicke auf **Test starten** und bestätige das Ziel. Die App prüft zuerst die Antwortzeiten und misst dann die Geschwindigkeit. Währenddessen kann die Verbindung kurz ausgelastet sein.
5. Unter **Zur FRITZ!Box** siehst du die Geschwindigkeit in Mbit/s. Wiederhole die Messung mit demselben Messort über die andere Verbindung. Im **Verlauf** steht der Wert unter **Lokaler Upload**. Schalte den Messpunkt nach dem Test wieder aus, wenn du ihn nur dafür aktiviert hast.

**Einordnung**  
Die Rechenleistung der Box kann das Ergebnis begrenzen. Vergleiche bei Verdacht auf einen Kabelfehler zuerst mit einem kurzen Kabel direkt an derselben Box. Für einen Test in beiden Richtungen kannst du **Lokaler Durchsatz (iPerf3)** mit einem zweiten Gerät verwenden.

**Voraussetzungen**  
Dieser Modus benötigt eine lokale IPv4-Adresse und iPerf2. Fehlt iPerf2, bietet die App die Installation beim Teststart an. Die Schnelldiagnose funktioniert weiterhin auch über IPv6.

## Was bedeutet die Darstellung?

Die Linien zeigen die Reihenfolge der Ziele. Alle Messungen beginnen am Notebook. Ein langsamer Internet-Download kann auch durch WLAN oder LAN verursacht werden. Die App misst den Abschnitt vom Router ins Internet nicht isoliert. Ein Ping bestätigt weder die mögliche Datenrate noch die fehlerfreie Funktion eines Kabels.

Fehlt die Standardroute, bleibt die lokale Prüfung verfügbar. Für **Erweiterte Testoptionen → Lokaler Durchsatz (iPerf3)** brauchst du ein zweites Gerät als Gegenstelle.

Unter Ubuntu teilen sich die Versionen 2.5, 2.6 und 3.x die Messhistorie und die Servereinstellungen. Umbenennen und Löschen wirkt in allen Versionen. Beim Öffnen einer früheren Messung zeigt der Netzplan die gespeicherten Werte. Mit **Zurück zum Test** kehrst du zur aktuellen Adapterauswahl zurück.

Prüfe exportierte Berichte, bevor du sie weitergibst. Sie können Netzwerknamen, IP-Adressen, Gerätekennungen, Messorte und Befehlsausgaben enthalten.

Die Netzplan-Tests laufen lokal mit simulierten Messdaten über `python3 -B -m unittest -v`.
