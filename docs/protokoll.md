# Protokoll der Remotesitzungs-Kanäle

Dieses Dokument legt das Protokoll fest, das Orca Remote und die
NVDA-Erweiterung RD Access Orca Mod gemeinsam sprechen. Es gilt für alle vier
Kombinationen:

- NVDA-Client mit NVDA-Server,
- NVDA-Client mit Orca-Server,
- Orca-Client mit NVDA-Server,
- Orca-Client mit Orca-Server.

Server ist der Screenreader in der Remotesitzung. Er erzeugt Sprache und
Braille. Client ist der Screenreader auf dem lokalen Rechner. Er gibt Sprache
und Braille aus und schickt Braille-Eingaben zurück.

Beide Erweiterungen werden immer in zueinander passenden Versionen installiert,
die beide dieses Protokoll sprechen. Es gibt keine Rückfallwege für ältere
Gegenstellen.

Für Sprache gilt ein Grundsatz: Der Server beschreibt, was gesagt werden soll. Der
Client entscheidet, wie es klingt. Ein Wert ist entweder nicht genannt und klingt
wie lokal, oder er ist ein Abstand zum lokalen Wert.

## Transport

- Es gibt zwei dynamische virtuelle Kanäle: `NVDA-SPEECH` und `NVDA-BRAILLE`.
  Jeder Kanal ist eine eigene Verbindung.
- Der Server öffnet den Kanal in der Sitzung. Auf der Client-Seite verbindet
  eine Brücke den Kanal mit dem Screenreader:
  - unter Windows `rd_pipe.dll` mit einer Named Pipe,
  - unter Linux das FreeRDP-Add-in `orca-remote` mit einem Unix-Socket.
- Die Brücke meldet dem Server den Zustand des Clients mit je einem Byte:
  - `0x11` (XON): Der Client ist verbunden.
  - `0x13` (XOFF): Der Client ist getrennt. Es kommt vor jedem weiteren XON auf
    demselben Kanal.
- Diese beiden Bytes gehören zum Transport, nicht zu den Nachrichten. Nur der
  Server empfängt sie.

## Nachrichten

- Jede Nachricht ist ein JSON-Objekt in UTF-8 auf einer eigenen Zeile mit
  abschließendem `\n`.
- Das Feld `type` ist Pflicht.
- Eine Zeile ist mit ihrem `\n` höchstens 256 KiB (262.144 Byte) lang. Die Grenze
  gilt für jede Zeile einzeln, gleich wie das Lesen den Datenstrom teilt.
- Es gibt kein Binärformat und kein Pickle.
- Protokollfehler sind: ungültiges JSON, doppelte Schlüssel, `NaN` und `Infinity`,
  ein unbekannter Typ, ein unbekanntes oder fehlendes Feld, ein falscher Datentyp und
  ein Wert außerhalb seiner Grenze. Wahrheitswerte und Kommazahlen sind keine ganzen
  Zahlen.
- Fehler werden in der Reihenfolge der Zeilen erkannt: Eine gültige Zeile wird
  verarbeitet, auch wenn im selben Lesevorgang eine fehlerhafte folgt.
- Bei einem Protokollfehler protokolliert die Empfängerseite den Fehler ohne den
  Inhalt und trennt die Verbindung.
- Der Empfänger prüft eine Nachricht vollständig, bevor er etwas daraus verwendet.
  Das Lesen einer Zeile ergibt nur einfache Werte, keine Objekte des Screenreaders.

## Verbindungsaufbau und Versionsprüfung

Die erste Nachricht jeder Seite ist `protocol_version`:

```json
{"type": "protocol_version", "version": 4, "channel": "NVDA-SPEECH", "software": "Orca Remote 0.5.0"}
```

- `version` ist die Protokollversion. Dieses Dokument beschreibt Version 4.
  Die Nummer gilt für beide Kanäle.
- `channel` ist der Name des Kanals, auf dem die Nachricht läuft.
- `software` nennt Programm und Version der sendenden Seite, höchstens
  128 Zeichen: `Orca Remote <Version>` oder `RD Access Orca Mod <Version>`.
  Der Text ist nur zur Anzeige gedacht. Keine Seite leitet daraus Verhalten ab.
- Wann gesendet wird:
  - Der Client sendet die Nachricht, sobald sein Kanal verbunden ist.
  - Der Server sendet sie nach dem XON. Nach jedem neuen XON sendet er sie
    erneut.
- Prüfung beim Empfang:
  - `version` wird zuerst geprüft. Bei Version 4 sind genau die vier gezeigten Felder
    erlaubt; ein fehlendes oder unbekanntes ist ein Protokollfehler.
  - Passt `channel` nicht zum Kanal, ist das ein Protokollfehler.
  - Weicht `version` ab, lehnt die Empfängerseite die Gegenstelle ab und
    trennt die Verbindung. Ebenso, wenn die erste Nachricht kein JSON-Objekt
    oder keine `protocol_version` ist: Dann spricht die Gegenstelle ein
    früheres Protokoll.
  - Die Ablehnung wird angesagt. Sie nennt beide Software-Texte und die Seite,
    die zu aktualisieren ist: die mit der kleineren Protokollversion; eine
    Gegenstelle ohne Software-Text heißt „eine ältere Erweiterung“. Beispiel:
    „Remotesitzung abgelehnt: RD Access Orca Mod 2.0.5-orca.28 auf dem
    Remotecomputer und Orca Remote 0.5.0 auf diesem Computer passen nicht
    zusammen. Aktualisieren Sie die Erweiterung auf dem Remotecomputer.“
  - Gehört wird die Ansage des Clients, also des Screenreaders, vor dem
    der Nutzer sitzt. NVDA sagt dieselbe Ablehnung höchstens alle fünf Minuten an
    und sucht als Server den abgelehnten Kanal so lange nicht erneut, außer ein
    Client verbindet sich wieder mit der Sitzung. Der Orca-Client beendet die
    Sitzung, weil sie ohne Sprache bliebe, und sagt die Ablehnung mit dem
    Ende der Sitzung an;
    der Orca-Server schreibt sie ins Journal.
- Es gibt keine weitere Aushandlung. Ein neues Feld braucht eine neue Version.

## Sprache (`NVDA-SPEECH`)

Nach der Begrüßung schickt der Client `output`, sobald er sprechen kann. Danach darf
der Server sprechen.

### Nachrichten des Clients

#### `output`

Beschreibt die lokale Ausgabe vollständig. Eine neue Nachricht ersetzt die alte. Alle
Felder sind Pflicht.

```json
{"type": "output",
 "languages": ["de-DE", "en-US"],
 "voices": [{"id": "Anna", "name": "Anna", "lang": "de-DE"},
            {"id": "Tom", "name": "Tom", "lang": "en-US"}],
 "features": ["rate", "pitch", "range", "volume", "characters", "break", "capitals"]}
```

- `languages`: Sprachen, in denen der Client sprechen kann. Die erste ist die Sprache
  seiner globalen Stimme. Die Liste ist leer, wenn der Synthesizer keine nennt. Dann
  spricht jeden Text die globale Stimme.
- `voices`: einzeln wählbare Stimmen mit Kennung, Anzeigename und Sprache. Die Liste
  darf leer sein.
  - Kennungen sind eindeutig. Die Sprache jeder Stimme passt zu einem Eintrag in
    `languages`. Alles andere ist ein Protokollfehler.
  - Stimmen ohne Sprache bietet der Client nicht an.
  - Passt die Liste nicht in die Grenze, lässt der Client erst Klangvarianten weg,
    dann Stimmen vom Ende. `languages` bleibt vollständig.
- `features`: was beim Client eine Wirkung hat. Möglich sind `rate`, `pitch`, `range`
  (Betonung), `volume`, `characters`, `break`, `phonemes`, `capitals`, `tone`,
  `sound` und `attributes`. Unbekannte Einträge übergeht der Server.
  - Alle Felder und Nachrichten sind immer gültig, auch wenn der Client sie nicht
    nennt. Er übergeht dann die Angabe und spricht den Text.
  - Einzige Ausnahme ist `attributes`, siehe
    [Einstellungen zwischen zwei NVDA](#einstellungen-zwischen-zwei-nvda).

#### Weitere Nachrichten des Clients

- `{"type": "progress", "utterance": 7, "mark": 3}`: Alle Marken bis 3 sind erreicht.
- `{"type": "done", "utterance": 7, "reason": "end"}`: Die Äußerung ist vorbei.
  `reason` ist `end` oder `cancelled`.
- `{"type": "pong"}`: Antwort auf `ping`.

### Nachrichten des Servers

#### `speak`

```json
{"type": "speak", "utterance": 7,
 "lang": "de", "punctuation": "some", "by": {"rate": 10},
 "parts": [{"mark": 1}, {"text": "Das Wort "},
           {"text": "house", "lang": "en"}, {"mark": 2},
           {"text": " bedeutet Haus."}]}
```

Jede Äußerung ist in sich vollständig. Nichts wirkt auf die nächste nach. Pflicht sind
`utterance` und `parts`. Wahlweise sind:

- `lang`: Sprache der Teile ohne eigene Angabe.
- `voice`: Kennung aus `voices`. Eine unbekannte ist kein Fehler.
- `by`: Abstände für `rate`, `pitch`, `range` und `volume`. Jeder Eintrag ist
  wahlweise.
- `punctuation`: `none`, `some`, `most` oder `all`. Fehlt es, ist der Text fertig
  aufbereitet, und der Client spricht keine Satzzeichen aus.
- `capitals`: `spell` (Großbuchstaben ansagen) oder `icon` (Klang). Fehlt es, sagt der
  Client nichts an.
- `kind`: `character` oder `key`. Der Text ist dann ein einzelnes Zeichen oder ein
  Tastenname, und `parts` enthält genau einen Textteil und sonst nichts. Ein
  Leerzeichen ist als `character` hörbar.

Ein Teil ist genau eines von diesen:

- `{"text": "…"}`, wahlweise mit `lang`, `by` und `characters`. Bei
  `"characters": true` wird der Text buchstabiert.
- `{"mark": n}`
- `{"break": n}`: Pause in Millisekunden.
- `{"phonemes": "…", "text": "…"}`: IPA-Lautschrift und Ersatztext, beide Pflicht.
  Kann der Client keine Lautschrift, spricht er den Ersatztext. Ist der leer, sagt er
  nichts.

#### Weitere Nachrichten des Servers

- `{"type": "cancel"}`: beendet alles, was vorher geschickt wurde.
- `{"type": "pause", "on": true}`: hält an; mit `false` geht es weiter.
- `{"type": "ping"}`
- `{"type": "tone", "hz": 440, "ms": 50, "left": 50, "right": 50}`: Signalton mit
  Lautstärke links und rechts.
- `{"type": "sound", "name": "focusMode"}`: ein Klang von NVDA. `name` ist kein Pfad.
  Der Client sucht ihn in einer festen Liste. Ein Name, der dort fehlt, ist kein
  Fehler und bleibt ohne Klang.

### Grenzen

| Wert | Grenze |
| --- | --- |
| Zeile | 262.144 Byte mit Zeilenende; geht allen anderen Grenzen vor |
| Text je Äußerung, mit Ersatztexten | 65.536 Byte als UTF-8, ohne Steuerzeichen außer Tabulator und Zeilenumbruch |
| Text bei `kind` | 1 bis 128 Zeichen, keine Steuerzeichen |
| Teile je Äußerung | 1 bis 4.096 |
| `utterance`, `mark` | 1 bis 2.147.483.646, streng steigend: `utterance` innerhalb der Verbindung, `mark` innerhalb der Äußerung |
| `languages`, `voices` | höchstens 512 und 1.024 Einträge |
| Stimmkennung, Stimmname | 1 bis 512 und 1 bis 256 druckbare Zeichen |
| Sprachcode | 1 bis 64 Zeichen aus A-Z, a-z, 0-9 und Bindestrich |
| `features` | höchstens 32 Einträge mit je 1 bis 32 druckbaren Zeichen |
| `by` | ganze Zahl, -100 bis 100 |
| `break` | 0 bis 10.000 ms, zusammen höchstens 10.000 ms je Äußerung |
| `phonemes` | 1 bis 1.024 druckbare Zeichen |
| `tone` | 20 bis 20.000 Hz, 1 bis 2.000 ms, links und rechts 0 bis 100 |
| `sound` | 1 bis 64 Zeichen aus A-Z, a-z, 0-9, Unterstrich und Bindestrich |
| offene Äußerungen | 16 |

Steuerzeichen sind die Zeichen der Unicode-Kategorie Cc. „Zeichen“ zählt
Unicode-Codepunkte. Der Absender hält die Grenzen ein.

### Vom Abstand zum gehörten Wert

Geschwindigkeit, Tonhöhe, Betonung und Lautstärke sind ganze Zahlen von 0 bis 100, wie
der Regler im Screenreader des Clients. Für jeden Textteil und jeden Wert rechnet der
Client:

> gehört = lokaler Wert für die Sprache des Textteils + Abstände

- **Lokaler Wert** ist der Wert, der gerade wirkt, also mit den lokalen
  Tastenänderungen.
- **Abstände** sind `by` der Äußerung, `by` des Textteils und die eigene Anhebung des
  Clients für entfernte Sprache. Letztere gibt es nur bei NVDA, nur für die Tonhöhe.
- **Begrenzt** wird einmal am Ende auf 0 bis 100: Tonhöhe 40 mit `by` -50 und am Teil
  `by` 30 ergibt 20.

Speech Dispatcher rechnet mit ganzen Zahlen von -100 bis 100. Umgerechnet wird mit
`(Wert + 100) / 2`, halbe Werte aufgerundet, zurück mit `Wert × 2 - 100`.

### Sprachen und Stimmen

**Vergleich.** Groß- und Kleinschreibung zählt nicht. Zwei Codes passen zusammen, wenn
der Teil vor dem ersten Bindestrich gleich ist.

**Code zum Sprechen.** Der Client verwendet den Code aus seiner eigenen Liste:

1. Passt genau ein Eintrag, gilt dieser.
2. Passen mehrere, gilt der gleiche Code.
3. Fehlt der gleiche, gilt der Teil vor dem Bindestrich, zum Beispiel `en`. Der
   Synthesizer wählt dann die Region. Ein Client, der dem Synthesizer keine Sprache
   ohne Region nennen kann, nimmt die übliche Region dieser Sprache.
4. Passt kein Eintrag, fehlt die Sprache.

**Wahl der Stimme.** Für jeden Textteil gilt der erste zutreffende Punkt:

1. die vom Server verlangte Stimme, wenn sie die Sprache des Textteils spricht,
2. der von Hand gewählte lokale Stimmensatz, falls es einen gibt, für jeden Text,
3. die Stimme des lokalen Stimmensatzes für die Sprache,
4. die globale lokale Stimme, wenn sie die Sprache spricht,
5. keine Stimme, nur die Sprache: Der Synthesizer nimmt seine Vorgabe,
6. fehlt dem Synthesizer die Sprache: die globale lokale Stimme.

Dazu gehört:

- Text ohne Sprache spricht die globale lokale Stimme.
- Die lokalen Werte kommen immer aus dem von Hand gewählten Stimmensatz, sonst aus dem
  Satz für die Sprache, sonst aus dem globalen Satz. Das gilt auch, wenn der Server
  eine Stimme verlangt.
- Hat ein Satz oder die globale Einstellung keine Stimme oder eine, die der
  Synthesizer nicht kennt, spricht dessen Vorgabe für die Sprache dieses Satzes.
- Stimmkennung und Sprachcode dienen nur zum Suchen in den eigenen Listen.
- Nichts aus `speak` ändert gespeicherte Einstellungen des Clients.

### Ablauf einer Äußerung

Eine Äußerung wartet, spricht oder ist beendet. Der Client spricht und meldet in der
Reihenfolge des Eingangs: Eine Äußerung ohne hörbaren Inhalt endet erst, wenn alle
früheren beendet sind.

**Ende**

- Auf jedes `speak` folgt genau ein `done`. Danach kommt für diese Äußerung nichts
  mehr.
- `end`: vollständig gesprochen, oder es gab nichts Hörbares. Alle Marken gelten als
  erreicht, auch ohne `progress`.
- `cancelled`: nicht vollständig gesprochen, gleich aus welchem Grund: `cancel`, eine
  lokale Ansage, ein anderes Programm oder ein Fehler des Synthesizers.
- Besteht eine Äußerung am Client aus mehreren Aufträgen an den Synthesizer, zählt das
  Ende des letzten. Bricht einer ab, ist die ganze Äußerung `cancelled`, und der Rest
  wird verworfen.
- Für Zeichen und Tasten meldet Speech Dispatcher kein Ende. Der Orca-Client schickt
  `end`, sobald er sie übergeben hat.
- Bei `cancelled` ohne eigenes `cancel` gibt der Server alles frei, was noch aussteht,
  und meldet keine ungelesene Marke als erreicht. Der Orca-Server meldet Speech
  Dispatcher `703 STOP`. Der NVDA-Server ruft auf dem Hauptthread `cancelSpeech` auf.

**Abbruch**

- `cancel` beendet alle wartenden und sprechenden Äußerungen. Für jede kommt ihr
  `done` mit `cancelled`, für schon beendete nichts.
- Ein `cancel` ohne offene Äußerung ist erlaubt und bleibt ohne Antwort. Der Client
  bricht trotzdem seine Ausgabe ab, damit auch ein übergebenes Zeichen verstummt.
- Der Client antwortet sofort, auch wenn sein Synthesizer hängt.
- Der Server wartet nicht auf die Antwort. Für ihn sind die Äußerungen mit dem Absenden
  beendet. Spätere Meldungen zu ihnen übergeht er.
- Beim Beenden wartet der Orca-Server höchstens eine Sekunde auf das `done` einer noch
  offenen Äußerung.

**Marken**

- `progress` gilt für alle Marken bis zur genannten, weil Synthesizer Marken auslassen.
- Der Server meldet bei `progress` alle Marken bis zur genannten in ihrer Reihenfolge
  weiter, bei `end` alle übrigen, bei `cancelled` keine mehr. Eine schon gemeldete
  Marke bleibt ohne Wirkung.
- `progress` für eine Marke, die es in der offenen Äußerung nicht gibt, ist ein
  Protokollfehler.
- Speech Dispatcher verlangt `701 BEGIN` vor jeder anderen Meldung. Der Orca-Server
  setzt deshalb eine eigene Marke 1 an den Anfang, außer bei `kind`. Die erste Meldung
  des Clients, gleich welche, löst `BEGIN` aus.

**Pause**

- `pause` schickt nur ein Server, der auch das Fortsetzen schickt. Das ist NVDA. Der
  Orca-Server macht aus der Pause von Speech Dispatcher einen Abbruch.
- Während der Pause beginnt und endet keine wartende Äußerung. Meldungen für schon
  Gesprochenes dürfen noch eintreffen.
- Nach dem Fortsetzen geht nichts nach der letzten gemeldeten Marke verloren. Der
  NVDA-Client setzt an derselben Stelle fort. Der Orca-Client spricht ab der letzten
  gemeldeten Marke neu, ohne Marke von vorn.
- `cancel` und das Ende der Verbindung heben die Pause auf.

**Neues `output`**

- Der Client schickt es, wenn sich eine Angabe darin ändert.
- Offene Äußerungen laufen weiter oder enden mit `cancelled`.
- Kann ein Client dauerhaft nicht mehr sprechen, schließt er die Verbindung.

**Verbindung**

- 15 Sekunden vom Öffnen bis `output`. Danach baut der Server die Verbindung neu auf.
- Nach `output` schickt der Server alle 0,5 Sekunden ein `ping`. Bleibt 5 Sekunden lang
  jede Nachricht aus, gilt der Client als verloren.
- Für das Sprechen gibt es keine Frist.
- Endet die Verbindung, schließt der Server jede offene Äußerung selbst ab, und der
  Client verstummt, auch aus einer Pause.

### Einstellungen zwischen zwei NVDA

NVDA als Server kann mit Erlaubnis Einstellungen des lokalen Synthesizers bedienen. Das
ändert den Client dauerhaft und ist keine Sprechanforderung. Dafür gibt es auf dem
Sprachkanal die Nachrichten aus [Attribute](#attribute), aber nur, wenn der Client
`attributes` in `features` nennt. Sonst sind sie ein Protokollfehler. Orca nennt es nie
und schickt sie nie.

Erlaubt sind nur `supportedSettings`, `setting_<id>`, `available<Id>s` und
`capsLockToggle`. Lesen und Schreiben geht nur für Einstellungen, die der Client in
`supportedSettings` angeboten hat. Typ, Bereich und Erlaubnis prüft der Client beim Anwenden.

### Orca als Server

Das Ausgabemodul für Speech Dispatcher bekommt von Orca fertige Zahlen und vergleicht
zwei:

- **w**: der Wert, den Orca für diese Äußerung schickt,
- **g**: der gespeicherte Wert im globalen Stimmensatz des Servers.

Beide werden auf 0 bis 100 umgerechnet. Sind sie gleich, nennt das Modul den Wert nicht.
Sonst schickt es `by` = w − g. Diese Formel gilt für Stimmensätze, Tasten,
Großbuchstaben, Links und Tastenecho.

Speech Dispatcher kennt g nicht. Die Erweiterung `orca_remote_control` schreibt die vier
Werte in eine Datei unter `$XDG_RUNTIME_DIR/orca-remote/`, eine je Anzeige
(`<Schlüssel>.voice.json`, Rechte 0600):

- Es gilt der im aktiven Profil gespeicherte Wert, sonst der im Profil `default`, sonst
  Orcas Vorgabe. Tastenänderungen und Einstellungen für einzelne Programme zählen nicht
  dazu, sie kommen als Abstand an.
- Geschrieben wird nur bei einer Änderung, vor dem Text, den Orca damit spricht. Beim
  Abschalten und beim Ende von Orca wird die Datei gelöscht.
- Fehlt die Datei, ist sie ungültig oder läuft ihr Orca nicht mehr, gelten als g die
  Vorgaben von Speech Dispatcher: 50, 50, 50 und Lautstärke 100.

| Speech Dispatcher | Nachricht |
| --- | --- |
| `rate`, `pitch`, `pitch_range`, `volume` | nichts oder `by` |
| `language` | `lang`; ohne brauchbaren Code nichts |
| `synthesis_voice` | `voice`, wenn der Client die Stimme anbietet und sie die Sprache spricht, sonst nichts |
| `punctuation_mode` | `punctuation` |
| `cap_let_recogn` | `capitals`; bei `none` nichts |
| `CHAR`, `KEY` | `kind` |
| SSML `<mark>` | `mark` |
| `<speak>`, `<s>`, `<p>`, `<voice>`, `<prosody>`, `<emphasis>`, `<say-as>` | nur ihr Text |
| Steuerzeichen im Text außer Tabulator und Zeilenumbruch | Leerzeichen |
| anderes SSML, `SOUND_ICON`, Steuerzeichen bei `CHAR` und `KEY` | abgelehnt |

**Langer Text.** Was nicht in eine Äußerung passt, teilt das Modul nach einem Leerzeichen
auf mehrere auf. Die nächste schickt es, sobald die vorige mit `end` beendet ist. Für
Speech Dispatcher bleibt es ein Auftrag mit einem Anfang und einem Ende.

**Stimmenliste für Orca.** Für jede Sprache des Clients kommt zuerst „Standardstimme“
(auf einem nicht deutschen Rechner „Default voice“), dann die einzelnen Stimmen.
„Standardstimme“ bedeutet: `voice` weglassen. Gleiche Namen unterscheidet das Modul
durch die Sprache oder eine Kennung. Bei einem neuen `output` ändert das Modul eine Zahl
in seiner Statusdatei. Die Erweiterung wählt es dann erneut, damit Orca die Liste neu
liest.

### Orca als Client

Die Erweiterung `orca_remote_session` schreibt die Spracheinstellungen des Orca, das die
Sitzung geöffnet hat, in `speech.json` im privaten Laufzeitverzeichnis
(`$XDG_RUNTIME_DIR/orca-remote/`, Rechte 0600): Ausgabemodul, globaler Stimmensatz, die
Sätze der Sprachen und den von Hand gewählten Satz, mit den Werten, die gerade wirken.
Sie schreibt beim Start von Orca, nach dem Neuladen der Einstellungen, vor dem Start
einer Sitzung und während einer Sitzung alle zwei Sekunden, jeweils nur bei geänderten
Werten. Der Sitzungshost liest die Datei neu, wenn sie ersetzt wurde.

- Benachbarte Teile mit gleichem Ergebnis bilden eine Gruppe. Marken und Pausen gehören
  zur Gruppe davor, am Anfang zur ersten. Jede Gruppe ist eine eigene Nachricht an
  Speech Dispatcher mit eigener Sprache, Stimme und eigenen Werten. SSML dient nur für
  Marken, Pausen und Buchstabieren.
- Ein einziger Faden schickt alle Befehle an Speech Dispatcher.
- Bei jedem `ping` prüft der Client die Verbindung zu Speech Dispatcher. Ist sie
  abgebrochen, enden alle übergebenen Äußerungen mit `cancelled`. Der Client verbindet
  sich neu, stellt das Ausgabemodul ein und liest die Stimmen neu. Haben sie sich
  geändert, folgt ein neues `output`.
- Stimmen, die ein Ausgabemodul ohne Neustart von Speech Dispatcher hinzubekommt,
  erscheinen erst nach einem Neustart oder in der nächsten Sitzung.
- Grenze: Läuft Speech Dispatcher noch, antwortet aber nicht mehr, bleibt die Äußerung
  bis zum nächsten `cancel` offen und die Sprache stumm, bis er wieder antwortet oder
  beendet wird.
- Verwendet Orca nicht Speech Dispatcher oder spricht es selbst über Orca Remote, nennt
  die Datei kein Modul und keine Stimmen. Es spricht dann das Standardmodul von Speech
  Dispatcher mit Orcas Werten.
- Der Client nennt in `features` weder `phonemes` noch `tone` noch `sound`.
- Die Optionen `--module`, `--voice`, `--rate`, `--pitch` und `--volume` des
  Sitzungshosts ersetzen einzelne Werte in allen Stimmensätzen, `--voice` nur die globale
  Stimme. `--own-speech-settings` schaltet die Übernahme aus Orca ab. Die
  Verbindungsliste setzt keine davon.

### Diagnose

Beide Seiten können je Äußerung eine Zeile schreiben. Text steht nie darin.

- **Orca-Server**: ab `LogLevel 4` in Speech Dispatchers Konfiguration, in der
  Protokolldatei des Moduls: Nummer, Sprache, Stimme und je Wert w − g = Abstand.
- **Orca-Client**: mit der Umgebungsvariablen `ORCA_REMOTE_SPEECH_LOG=1` in
  `~/.local/state/orca-remote/speech.log`: Nummer, verlangte und verwendete Sprache und
  Stimme, je Wert lokal + Abstand = gehört, eine nicht verwendete Stimme des Servers und
  den Grund des Endes.

## Attribute

Attribute beschreiben Zustand, der sich zur Laufzeit ändern kann. Sie gehören zum
Braillekanal; auf dem Sprachkanal gibt es sie nur
[zwischen zwei NVDA](#einstellungen-zwischen-zwei-nvda).

- `{"type": "attribute_request", "attribute": "<name>"}` fragt einen Wert an.
- `{"type": "attribute_value", "attribute": "<name>", "value": <JSON-Wert>}`
  beantwortet die Anfrage. Ändert sich der Zustand, sendet die zuständige Seite
  die Nachricht auch unaufgefordert.
- Auf dem Braillekanal sendet der Client direkt nach der `protocol_version` des Servers
  unaufgefordert `supportedSettings`, `displayDimensions` und `gestureMap`. Der Server
  wartet auf sie.
- Der Client beantwortet Anfragen nach diesen Werten jederzeit. Der Orca-Server fragt
  nach dem ersten `displayDimensions` alle 0,5 Sekunden danach. Die Antwort ist das
  Lebenszeichen: Bleibt 5 Sekunden lang jede Nachricht aus, gilt der Client als verloren.
- Ein unbekanntes Attribut und ein Wert, der nicht der hier beschriebenen Form
  entspricht, sind ein Protokollfehler. Das gilt auch für Werte, die der Empfänger nicht
  verwendet.

### Allgemeine Attribute

- `timeSinceInput` (vom Server, ganze Zahl in Millisekunden ab 0): Zeit seit der
  letzten Eingabe in der Sitzung. Der Client entscheidet damit, welche Seite
  die Braillezeile führt.
- `capsLockToggle` (vom Server): Zustand der Feststelltaste in der Sitzung,
  `true` oder `false`. Der Orca-Server kennt ihn nicht und meldet `null`.
  Der Orca-Client wertet das Attribut nicht aus: Sein Sitzungsfenster stellt
  beim Verlassen den lokalen Zustand von vor dem Betreten wieder her, und
  xfreerdp gleicht beim Betreten den Zustand der Sitzung an.
- `supportedSettings` (vom Client, [Liste von Einstellungen](#form-der-einstellungen)):
  Diese Einstellungen der lokalen Ausgabe kann der Server über
  `setting_<id>` lesen und ändern. Der Orca-Client meldet eine leere Liste.
- `setting_<id>` (beide Richtungen): Wert einer Einstellung aus
  `supportedSettings`: ganze Zahl, Wahrheitswert oder Text, vom Client auch `null`, wenn
  er ihn nicht nennt.
- `available<Id>s` (vom Client auf Anfrage): die möglichen Werte einer Einstellung der
  Klasse `DriverSetting`. Im Namen steht `id` mit großem Anfangsbuchstaben und sonst
  klein, zum Beispiel `availableVoices` für `voice`.

### Form der Einstellungen

`supportedSettings` ist eine Liste mit höchstens 64 Einträgen und eindeutigen `id`.
Jeder Eintrag ist ein Paar aus Klasse und Feldern. Alle Felder sind Pflicht, andere sind
nicht erlaubt:

```json
[["NumericDriverSetting",
  {"id": "rate", "displayNameWithAccelerator": "&Rate", "displayName": "Rate",
   "availableInSettingsRing": true, "defaultVal": 50,
   "minVal": 0, "maxVal": 100, "minStep": 1, "normalStep": 5, "largeStep": 10}],
 ["BooleanDriverSetting",
  {"id": "rateBoost", "displayNameWithAccelerator": "Rate boos&t",
   "displayName": "Rate boost", "availableInSettingsRing": true, "defaultVal": false}],
 ["DriverSetting",
  {"id": "voice", "displayNameWithAccelerator": "&Voice", "displayName": "Voice",
   "availableInSettingsRing": true, "defaultVal": null}]]
```

- `id`: 1 bis 64 Zeichen, ein gültiger Python-Bezeichner ohne Unterstrich am Anfang.
- `displayNameWithAccelerator`, `displayName`: Text mit 1 bis 512 Zeichen.
- `availableInSettingsRing`: Wahrheitswert.
- `defaultVal`:
  - bei `NumericDriverSetting` eine ganze Zahl von `minVal` bis `maxVal`; auch die
    übrigen fünf Zahlen sind ganz,
  - bei `BooleanDriverSetting` ein Wahrheitswert,
  - bei `DriverSetting` `null` oder Text mit höchstens 512 Zeichen.

`available<Id>s` ist ein Objekt. Jeder Schlüssel ist ein möglicher Wert mit 1 bis 512
Zeichen, jeder Wert ein Paar aus Klasse und Feldern:

```json
{"Anna": ["VoiceInfo", {"id": "Anna", "displayName": "Anna", "language": "de_DE"}],
 "max": ["StringParameterInfo", {"id": "max", "displayName": "Max"}]}
```

`id` gleicht dem Schlüssel, `displayName` hat 1 bis 512 Zeichen, `language` ist `null`
oder Text mit 1 bis 64 Zeichen.

## Braille (`NVDA-BRAILLE`)

Attribute des Clients:

- `displayDimensions`: `[Spalten, Zeilen]` der lokalen Zeile, mit höchstens
  512 Zellen und 16 Zeilen. `[0, 0]` bedeutet: keine Zeile. Der Client sendet
  den Wert bei jeder Änderung.
- `gestureMap`: Zuordnung der Gesten der lokalen Zeile als
  `["GlobalGestureMap", {"<Modul.Klasse>": {"<Skript>": ["<Geste>", …]}}]`. Statt der
  Liste ist auch eine einzelne Geste als Text erlaubt. `null` heißt, die Zeile hat keine
  Zuordnung. Der Orca-Client meldet die leere Zuordnung `["GlobalGestureMap", {}]`.

Attribut des Servers:

- `brailleInputForms`: Liste der Eingabeformen als Text, die der Server annimmt.
  - NVDA-Server: `["action", "gesture"]`.
  - Orca-Server: `["action"]`.

Nachrichten vom Server:

- `display`: `{"type": "display", "cells": [...]}`
  - Die Liste enthält genau Spalten × Zeilen Punktmuster von 0 bis 255.
  - Ein Bild mit anderer Länge stammt aus der Zeit vor einer Größenänderung.
    Der Client verwirft es.
  - Der Client behält das letzte Bild und zeigt es wieder an, wenn die
    Sitzung den Fokus zurückbekommt.

Nachrichten vom Client:

- `braille_input` hat eine von zwei Formen. Welche der Client nimmt, hängt von
  `brailleInputForms` ab.
  - Aktionsform, die jeder Server versteht:
    `{"type": "braille_input", "action": a, "argument": n}`. Mögliche
    Aktionen:
    - `pan_left`, `pan_right`: Zeile zurück oder weiter schieben.
    - `line_up`, `line_down`: vorige oder nächste Zeile.
    - `route`: Routing-Taste, `argument` ist die Zelle.
    - `focus`: zum Fokus springen.
    - `dots`: Brailleeingabe, `argument` ist das Punktmuster von 0 bis 255.
      0 bedeutet die Leertaste allein.
    - `key`: Taste, `argument` ist 1 für Eingabe oder 3 für Rückschritt.
  - Gestenform, nur wenn der Server sie anbietet:
    `{"type": "braille_input", "gesture": {"source": str, "id": str,
    "routingIndex": int|null, "model": str|null, "dots": int, "space": bool}}`.
    - Der NVDA-Client nutzt sie, damit die eigene Gestenzuordnung des Nutzers
      gilt.
    - Ein NVDA-Server führt Aktionen über die entsprechenden NVDA-Skripte aus,
      zum Beispiel `braille_scrollBack` oder `braille_routeTo`.

## Beispieldateien

`tests/protocol/` enthält Beispiele als JSON. Sie gehören zu diesem Protokoll: Jede
Umsetzung prüft sich damit und übernimmt das Verzeichnis unverändert. `examples.py`
liest sie nur mit der Standardbibliothek von Python.

Schreibweisen in den Dateien:

- `{"$text": "a", "count": 3}` steht für `"aaa"`.
- `{"$list": …, "count": 3}` steht für eine Liste mit drei Einträgen. Darin steht `"#"`
  für die Nummer des Eintrags ab 1, ein `#` in einem längeren Text für ihre Ziffern.
- `line` ist eine Zeile im Wortlaut ohne `\n`, `message` eine Nachricht als Objekt.

**`framing.json`**: Liste von Datenströmen. `pieces` ergeben aneinandergefügt den Strom,
`hex` nennt ihn als Bytes, `block` die Größe jedes Lesevorgangs. `types` sind die Werte
von `type` in der Reihenfolge, nur ihre Anzahl oder `"protocol error"`.

**`messages.json`**:

- `hello`: erste Zeile des anderen auf `NVDA-SPEECH`. `result` ist `accepted`,
  `peer is older`, `peer is newer` oder `protocol error`.
- `client`, `host`: Nachrichten des Clients und des Servers. `valid` wird angenommen,
  `invalid` ist ein Protokollfehler. `canonical` nennt die Nachricht, wie sie ein
  Absender ohne überflüssige Angaben schreibt.
- `invalid_without_attributes`: ein Protokollfehler, wenn der Client `attributes` nicht
  nennt.

**`calculation.json`**:

- `percent`, `ssip`: Paare für die Umrechnung von Speech Dispatcher und zurück.
- `heard`: lokaler Wert, Abstände, gehörter Wert.
- `host_offsets`: was Speech Dispatcher schickt (`sent`), was gespeichert ist (`saved`),
  beide von -100 bis 100, und der Abstand (`by`).
- `languages`: verlangter Code, Liste des Clients und Code zum Sprechen; `null` heißt,
  die Sprache fehlt.
- `voice_choice`: Stimmen des Synthesizers und Fälle mit globalem Satz (`primary`),
  Sätzen (`sets`), von Hand gewähltem Satz (`chosen`), verlangter Sprache und Stimme.
  `used` nennt Sprache, Stimme und Geschwindigkeit; `null` als Stimme heißt, keine zu
  nennen.

**`lifecycle.json`**: Abläufe aus Schritten. Jeder Schritt nennt ein Ereignis und was
darauf sofort folgt. Fehlt eine Folge, darf nichts gesendet, gesprochen oder gemeldet
werden.

- Abläufe unter `client`, Ereignisse:
  - `host`: Nachricht des Servers,
  - `synthesizer`: Meldung des Synthesizers zu dem Auftrag mit diesem Text: eine Marke
    (`mark`), `end` oder `stopped`,
  - `output`: Die lokale Ausgabe hat sich so geändert,
  - `closed`: Die Verbindung endet.
- Folgen am Client:
  - `client`: gesendete Nachrichten,
  - `speaks`: Texte der Aufträge an den Synthesizer,
  - `speaks_again`: ebenso nach einer Pause, für einen Client, der neu ansetzt; einer,
    der an derselben Stelle fortsetzt, gibt keinen neuen Auftrag,
  - `silenced`: Die Ausgabe wird abgebrochen oder in der Pause angehalten,
  - `protocol_error`: Die Verbindung endet mit einem Protokollfehler.
- `repeat` wiederholt einen Schritt, mit `#` als Nummer. `several_orders` kennzeichnet
  Abläufe, die nur ein Client mit mehreren Aufträgen je Äußerung kennt.
- Abläufe unter `host`, Ereignisse: `speak` mit den Marken, die das Programm auf dem
  Server gesetzt hat, `cancel`, `client` (Nachricht des Clients) und `closed`. `reports`
  nennt, was der Server seinem Programm meldet: `begin`, `mark <Name>`, `end`,
  `stopped`. Ein Name als `mark` einer Nachricht steht für die Nummer, die der Server
  dieser Marke gegeben hat.
