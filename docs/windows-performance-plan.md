# Windows-Performanceplan für HomeNetLens

HomeNetLens soll unter Windows 11 x64 beim Wechsel zwischen **Diagnose**, **Verlauf**, **Details** und **Einstellungen** zügig reagieren. In der portablen Vorschau ist beim Klicken sichtbar, wie sich die nächste Ansicht aufbaut. Das ist der erste Fall für die Optimierung. Die App bleibt als einzelne portable EXE nutzbar.

## Technologieentscheidung

HomeNetLens bleibt für die nächste Version bei **Python und Tkinter**. Für den aktuellen Funktionsumfang genügt der bestehende Stack. Zuerst wird die Reaktionszeit beim Menüwechsel gemessen und die Zeichenarbeit gezielt reduziert. Die Ausgabeziele sind weiterhin die portable EXE für Windows 11 x64 und die AppImage für Ubuntu 24.04 und 26.04 LTS.

## Was die Prüfung gezeigt hat

| Bereich | Beobachtung | Einordnung |
| --- | --- | --- |
| Menüwechsel | `App.page_changed()` in `homenetlens.py` setzt bei jedem Wechsel den Stil aller Navigationsbuttons und plant `paint_map()` ein. Die Zeichenroutine ändert mehrere Widgets und Layouts, bevor sie prüft, ob die Diagnose sichtbar ist. Auf der sichtbaren Diagnose löscht und erstellt sie die Elemente beider Zeichenflächen auch dann neu, wenn ihre Hintergrundbilder bereits im Speicher liegen. | Dieser Codepfad erklärt zusätzliche Arbeit bei einem normalen Klick. Wie viel davon die sichtbare Verzögerung verursacht, muss auf Windows gemessen werden. |
| Detailansichten | Größenänderungen lösen Anpassungen an den Messkarten aus. Die Diagramme für Latenz und Server werden bei Größenereignissen neu gezeichnet. | Prüfen, ob ein einziger Reiterwechsel mehrere Layout- oder Zeichendurchläufe auslöst. |
| Ressourcenbedarf | Die Größe der EXE zeigt weder die CPU-Last noch den Arbeitsspeicherverbrauch der geöffneten App. Windows-Messwerte zu CPU, Arbeitsspeicher und Zeichendauer liegen noch nicht vor. | Ein kurzer Arbeitsstoß beim Zeichnen kann sich träge anfühlen. Ob CPU oder Speicher auch im Leerlauf auffällig sind, wird separat erfasst. |
| EXE-Start | Die geprüfte Vorschau ist 27,2 MiB groß und enthält 977 zu entpackende Dateieinträge mit insgesamt rund 60 MiB. Rund 11,2 MiB davon sind identische zusätzliche DLL-Kopien. | PyInstaller entpackt bei jedem Start. Dieser Aufwand betrifft das Öffnen der EXE. [PyInstaller zum Ein-Datei-Modus](https://pyinstaller.org/en/stable/operating-mode.html#how-the-one-file-program-works) |
| Netzwerkdiagnose | Ein simulierter LAN-Schnelltest mit IPv4 und IPv6 startete ab „Test starten“ 15 PowerShell-Prozesse. Mit vier erfolgreich simulierten Downloadservern waren es 23. Ein stummes Ping-Ziel kann mit 50 Anfragen bis zu rund 40 Sekunden aufhalten, weil jede Anfrage am selben Ziel nacheinander wartet. | Adapter- und Messwartezeit getrennt vom Menüwechsel messen. Ein gewöhnlicher Reiterwechsel startet diese Messungen nicht. |

## Umsetzung in dieser Reihenfolge

1. **Menüwechsel auf Windows messen.** Auf demselben Windows-11-PC vor und nach der Änderung dieselben Klickfolgen testen. Die Zeit vom Klick bis zur vollständig sichtbaren und bedienbaren Seite erfassen. Dazu die Dauer von `page_changed()`, `paint_map()` und den Diagrammfunktionen sowie die Anzahl der Layout- und Zeichendurchläufe pro Wechsel protokollieren. Ersten und wiederholten Wechsel getrennt betrachten. Im Leerlauf und während der Klickfolge CPU-Last und Arbeitsspeicher des App-Prozesses erfassen. Zeitprotokolle brauchen keine IP-Adressen, Netzwerknamen oder Messinhalte.
2. **Überflüssige Layoutarbeit und Neuzeichnungen reduzieren.** Nur die Navigationsbuttons neu konfigurieren, deren Zustand sich ändert. Bei ausgeblendeter Diagnose die Arbeit am Netzplan vor den Layoutänderungen abbrechen und nötige Aktualisierungen für das nächste Öffnen vormerken. Vorhandene Canvas-Elemente beibehalten und Texte, Positionen oder Bilder gezielt aktualisieren, wenn sich der Inhalt oder die Größe ändert. Mehrere Größenereignisse zusammenfassen. Die Diagramme nur für sichtbare Reiter und bei geänderten Daten oder Abmessungen neu zeichnen.
3. **Datenzugriffe vom Zeichnen trennen.** Adaptererkennung und Lesen der Berichte im Hintergrund ausführen. Die Tk-Oberfläche übernimmt fertige Ergebnisse und ergänzt den Verlauf nach einer Messung gezielt. Dialoge, Seitenwechsel und Laden eines Berichts bleiben auch bei einem größeren Verlauf bedienbar.
4. **EXE-Start getrennt optimieren.** Die doppelten DLLs aus dem Paket entfernen und prüfen, welche Bildmodule für Logo und Netzplan gebraucht werden. Einen Ordner-Build aus demselben Quellstand als Vergleich für die Startmessung verwenden. Die portable Einzeldatei erneut bauen und prüfen, ob Tkinter, iPerf2 und iPerf3 daraus starten.
5. **Schnelltest separat beschleunigen.** Wiederholte PowerShell-Starts durch gebündelte oder direkte Windows-Abfragen reduzieren. Die Dauer einer schnellen ersten Einschätzung und einer ausführlichen Paketverlustmessung getrennt prüfen. Adapterbindung und Routenprüfung bei gleichzeitig aktivem LAN und WLAN verifizieren. Durchsatztests mit FRITZ!Box und iPerf3 bleiben verfügbar.

## Abnahme auf Windows 11 x64

- Die bestehende und die optimierte EXE auf demselben Rechner bei gleicher Auflösung und Windows-Skalierung vergleichen. Mit leerem und gefülltem Verlauf, ohne und mit geladenem Messbericht prüfen. Pro Klickfolge mehrere Durchläufe auswerten und typische sowie langsamere Wechsel dokumentieren.
- Die Oberfläche zeigt beim wiederholten Wechsel zwischen Diagnose, Verlauf, Details und Einstellungen keinen sichtbaren schrittweisen Neuaufbau. Ein erneuter Wechsel auf eine unveränderte Seite löst keinen vollständigen Neuaufbau ihrer Zeichenelemente aus.
- Unter englischer und deutscher Oberfläche prüfen, dass Auswahl, Verlauf, Diagramme und laufender Messstatus beim Wechsel korrekt bleiben.
- Die Auswertung nennt getrennt die Zeiten für EXE-Start, Menüwechsel und Messung. CPU-Last und Arbeitsspeicher während des Menüwechsels und im Leerlauf zeigen, ob es einen anhaltenden Ressourcenbedarf gibt.


## Umsetzung in Version 3.0.2

Im kontrollierten Windows-Quellcodetest wurden die Versionen 3.0.1 und 3.0.2 zweimal abwechselnd mit jeweils zehn Seitenwechseln beziehungsweise Adapterwechseln pro Aktion gemessen. In beiden Fällen: Tk 8.6.15, Pillow 13.0.0, 1050 x 715 Pixel, gleiche simulierte Adapter und leerer Verlauf. Die folgende Tabelle zeigt die Spanne der beiden Medianwerte (Millisekunden). Es handelt sich nicht um EXE-Kaltstartzeiten.

| Aktion | 3.0.1 | 3.0.2 |
| --- | ---: | ---: |
| Diagnose | 168,5–174,0 | 16,5–17,5 |
| Verlauf | 52,1–53,3 | 20,7–23,1 |
| Details | 59,7–62,0 | 33,6–35,2 |
| Einstellungen | 143,9–144,7 | 23,8–24,4 |
| LAN-/WLAN-Wechsel | 70,4–71,7 | 7,2–7,3 |

## Portable Windows-EXE 3.1.0

Der [Offline-Benchmark](../packaging/README.md#portable-windows-exe) der gebauten EXE verwendet simulierte Daten. Bei 1050 × 715 Pixeln und Tk 8.6.15 ergaben sich aus je zehn Durchläufen die folgenden Zeiten.

| Aktion | Median in ms | Maximum in ms |
| --- | ---: | ---: |
| Diagnose | 15,95 | 17,32 |
| Verlauf | 20,34 | 40,25 |
| Details | 41,25 | 66,00 |
| Einstellungen | 23,44 | 37,27 |
| LAN-/WLAN-Wechsel | 12,75 | 50,92 |

Der Aufbau der Oberfläche im laufenden Prozess dauerte 395,45 ms. Der Kaltstart einschließlich Entpacken der EXE und die Dauer echter Netzabfragen sind separat zu messen. Die Werte hängen vom Rechner und der Skalierung ab. Ein direkter Vergleich der EXE mit den früheren Quellcodetests ist nur eingeschränkt möglich.

Für die Prüfung der nativen Windows-ICMP-API und der iPerf-Clients ist eine Umgebung mit den benötigten Netzwerk- und Prozessrechten erforderlich. Die Archivprüfung kontrolliert die Dateien der eingebetteten Clients. Die Funktion im Netzwerk wird mit den [Pakettests](../packaging/README.md#release-checks) geprüft.
