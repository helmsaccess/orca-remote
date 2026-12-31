# Orca Remote

> **This project has moved to [SilkThread](https://github.com/helmsaccess/SilkThread).**
> Orca Remote and RD Access Orca Mod were merged into SilkThread, which continues their
> development for NVDA on Windows and Orca on Linux in one repository.
> Orca Remote is no longer developed.
> SilkThread does not connect to Orca Remote or RD Access Orca Mod: both computers need SilkThread.
> SilkThread has no release yet; its first release will be 0.8.0. Until then the releases here stay available.

Orca Remote connects the [Orca](https://orca.gnome.org/) screen reader on Linux with the screen reader of another computer over an ordinary Remote Desktop (RDP) connection.
The screen reader in the remote session sends its speech as text, and the computer you sit at speaks it with its own synthesizer and voices.
Braille cells and braille input travel over the same connection, so your local braille display works in the remote session.
No additional network connection between the two computers is needed.

On Windows, Orca Remote needs [RD Access Orca Mod](https://github.com/helmsaccess/rdAccess), a fork of [RDAccess](https://github.com/leonardder/rdAccess) by Leonard de Ruijter.
RDAccess provides the remote desktop channels and the client integration that Orca Remote builds on.
Many thanks to Leonard de Ruijter for RDAccess and RD Pipe, and to the developers of Orca, Speech Dispatcher, BRLTTY, xrdp and FreeRDP, on whose interfaces this project is built.

* Author: Emanuel Helms (<emanuel@helmsaccess.de>)
* Windows counterpart: [RD Access Orca Mod](https://github.com/helmsaccess/rdAccess)
* License: GNU General Public License, version 2 or later

## Directions

| You sit at | Remote computer | On your computer | On the remote computer |
| --- | --- | --- | --- |
| Windows with NVDA | Linux with Orca | RD Access Orca Mod | Orca Remote, xrdp |
| Linux with Orca | Windows with NVDA | Orca Remote, FreeRDP 3 with the add-in from `native/` | RD Access Orca Mod |
| Linux with Orca | Linux with Orca | Orca Remote, FreeRDP 3 with the add-in from `native/` | Orca Remote, xrdp |

Connections that start on Linux need additions to Orca's extension interface that no Orca release contains yet, see [Requirements](#requirements).
With other Orca versions, Orca Remote works on the remote computer only.

## Matching versions

Orca Remote 0.5.1 belongs to RD Access Orca Mod 2.0.5-orca.29.
Both speak protocol version 4, one version for speech and braille.
Earlier versions of either side are not supported: a different version is refused, and the screen reader of the computer you sit at announces which side needs an update.
Always update both computers together.

## How it works

On a Linux computer that is the remote computer, in the session of the user who logs in through xrdp:

* A Speech Dispatcher output module, `orca-remote`, sends Orca's speech over the RDP virtual channel `NVDA-SPEECH`.
  Progress, completion and cancellation of every utterance are reported back, so Orca's say all, interruption and index marks behave as with a local voice.
* The Orca extension `orca_remote_control` switches Orca to remote speech once the connected computer is ready, and back to the previous local voice when the connection is lost.
* A braille bridge uses Orca's normal BrlAPI path with a private BRLTTY instance and BRLTTY's AT-SPI2 screen driver.
  Translation, contracted braille and cursor come from Orca and BRLTTY; the finished cells are sent over the virtual channel `NVDA-BRAILLE`.
  Panning, routing, braille dots and editing keys from the local display come back as input to Orca.

On a Linux computer you sit at:

* The Orca extension `orca_remote_session` offers a list of remote connections and shows each session in its own window with FreeRDP.
* An add-in for FreeRDP passes the two channels to Orca Remote.
* Speech goes to the local Speech Dispatcher with the settings of the local Orca, braille to the local BrlAPI.

Speech texts are not logged.

## Requirements

Every Linux computer:

* Orca 51, or the development version 52.alpha (the extension interface is still marked experimental)
* Speech Dispatcher 0.12
* BRLTTY 6.9.1 with its Python bindings and the AT-SPI2 screen driver
* xrdp 0.10 with `libxrdpapi`; the installer also checks for this library on a computer that only opens connections
* Python 3.11 or later on x86_64

The installer refuses other versions of Orca, Speech Dispatcher and BRLTTY.
Used on openSUSE Leap 16.1 with Orca 52.alpha, Speech Dispatcher 0.12.1 and xrdp 0.10.6.1; earlier versions of Orca Remote were also tested on openSUSE Tumbleweed with Orca 51.1.

Additionally, to open connections from Linux:

* FreeRDP 3 (`xfreerdp`) and the add-in built from `native/orca-remote-freerdp.spec` against the installed FreeRDP version
* An X11 session
* An Orca whose extensions can offer commands in sleep mode (`available_in_sleep_mode`) and which has the related additions for user extensions.
  They are not part of Orca 51 or of Orca's main branch.
  Without them, the installer and the extension's settings say that this Orca cannot open remote sessions; connections from other computers still work.

Windows computer:

* NVDA 2026.1 or later with [RD Access Orca Mod](https://github.com/helmsaccess/rdAccess) 2.0.5-orca.29
* To connect to Linux: the Windows Remote Desktop client (mstsc), and outgoing remote sessions enabled in the add-on (the default)

## Installation

Download `orca-remote-0.5.1-opensuse-x86_64.run` from the [releases](https://github.com/helmsaccess/orca-remote/releases) and compare it with `SHA256SUMS`.
Run it as the desktop user, inside the graphical session, without root rights:

```sh
chmod +x orca-remote-0.5.1-opensuse-x86_64.run
./orca-remote-0.5.1-opensuse-x86_64.run --check
./orca-remote-0.5.1-opensuse-x86_64.run
```

`--check` only checks the requirements.
Afterwards log out and log in again, so that Orca and Speech Dispatcher load the new components.
On Windows, install the `.nvda-addon` file of RD Access Orca Mod 2.0.5-orca.29 and restart NVDA.

The installer only writes files of the current user:

* the Orca extensions `orca_remote_control` and `orca_remote_session` in `~/.local/share/orca/extensions/`, approved through Orca's `--approve-extension`;
* a start wrapper for the Speech Dispatcher module in `~/.local/libexec/speech-dispatcher-modules/`;
* if the existing Speech Dispatcher configuration lists modules explicitly, a marked section in `~/.config/speech-dispatcher/speechd.conf`.

System packages, system Python, global configuration and the system BRLTTY service are not changed.
Previous versions of the files it manages are kept in `~/.local/state/orca-remote/install.json`.

For an Orca build with its own program name, `--orca PROGRAM` names the program; the option can be given several times.
Later updates without the option apply to the same programs.

To update, run a newer `.run` file the same way.
To remove Orca Remote:

```sh
./orca-remote-0.5.1-opensuse-x86_64.run --uninstall
```

Uninstalling revokes the extension approval, removes the installed files, restores files that existed before and switches Orca profiles that still use Orca Remote back to the saved local voice.

## Voices and speech settings

The session sounds like the screen reader of the computer you sit at.
That computer speaks with its own synthesizer; a local Orca also uses its own voice sets, with voice and values for each language.

* Rate, pitch, intonation and volume on the remote computer count only as the difference to the global voice set saved there.
  If you make the remote Orca faster with its keys, the session becomes faster by the same amount.
  NVDA applies differences in rate, pitch and volume, but not in intonation.
* A voice set for a language on the remote computer works the same way: its difference to the global voice set there is added to your local value.
* The global voice set of the remote computer is only the reference and is not used in the session.
  Orca says so when you save a changed one. Languages with their own voice set there then sound different, because their difference has changed.
* A voice chosen on the remote computer is used when your computer has it and it speaks the language of the text.
  Otherwise your local voice for that language speaks.
  NVDA offers its voices only while "Allow the remote computer to change speech and braille settings, including the voice" is enabled in RD Access Orca Mod.
  The differences in rate, pitch and volume work without this permission.
* Orca on the remote computer lists the languages and voices of your computer.
  "Default voice" stands for the voice your computer uses for that language.

For example, your computer uses rate 75 for German and 73 for English, and the global voice set on the remote computer has rate 47:

| On the remote computer | German | English |
| --- | --- | --- |
| nothing changed | 75 | 73 |
| rate raised from 47 to 57 | 85 | 83 |
| own voice set for English with rate 37 | 75 | 63 |

If every session is too slow or too fast, change the setting on the computer you sit at.

## Usage on the remote computer

* Orca Remote switches to remote speech when the connected computer reports that it is ready, and back to the local voice when the connection ends.
  If you choose another synthesizer in Orca meanwhile, Orca Remote leaves your choice alone and stops switching automatically.
* Orca+Shift+F12 switches to local speech and turns the automatic switching off.
  Commands for remote speech, remote braille and the connection status can be assigned in Orca's key bindings.
  The status command also names the current differences in rate, pitch, intonation and volume.
* The extension's settings cover automatic speech, remote braille and connection announcements.
* For local fallback speech, the Linux session needs working audio output of its own, for example xrdp's audio redirection.

BRLTTY 6.9.1 does not yet offer per-user BrlAPI sockets.
The braille bridge therefore runs a private BrlAPI server bound only to `127.0.0.1` with a private key file.

If xrdp is installed in another location, `ORCA_REMOTE_XRDP_LIBRARY` can name the absolute path of its `libxrdpapi.so`.
It must be set identically for the installer, Orca and Speech Dispatcher.

## Opening a connection from Linux

Orca+Control+R opens the list of remote connections, where connections are added, edited, deleted and started.
The certificate of the remote computer is shown for confirmation when a connection is set up; a password can be kept in the keyring.
In the session window Orca is silent and all other keys go to the session, including the Orca key:

| Key | Effect |
| --- | --- |
| Shift+Alt+Page Down | Leave the session: the window is minimized and the session goes on. |
| Shift+Alt+Backspace | End the session: the window closes and the connection is cut. |
| Shift+Alt+Enter | Switch between full screen and a window. |
| Shift+Alt+S | Report the state of the session. |
| Right Control alone | Release the keyboard, so that Alt+Tab works locally. |

The first four keys can be changed in Orca's key bindings, in the group "Orca Remote connections".

Orca announces every end of a session with its reason, if it is known.
A session without speech from the remote computer is ended: about three seconds after an incompatible version was refused, or 60 seconds after the remote desktop appeared, with a warning after 30 seconds.
`~/.local/state/orca-remote/sessions.log` records the course of each session without names, addresses, accounts or passwords.

## Known limitations

* The login screen and the Windows secure desktop are not supported.
* Speech Dispatcher sound icons are rejected. Orca on the local computer does not play the tones and sounds of a remote NVDA.
* Connections from Linux are tested under X11 only, not under Wayland. Connections between two Linux computers are tested in a test environment only.
* With Orca on the local computer, a changed size of the braille display takes effect in the next session.
* If the local Speech Dispatcher runs but no longer answers, the session stays silent until it answers or is ended.
* mstsc does not reconnect automatically after a lost TCP connection to xrdp 0.10.6.1, which does not provide the RDP auto-reconnect feature; opening mstsc again reconnects.
* xrdp 0.10.6.1 can run out of dynamic channel slots after many reconnections; a fix is proposed in [xrdp pull request 3888](https://github.com/neutrinolabs/xrdp/pull/3888).
* Orca 51.1 can misplace selection marks in labelled fields with contracted braille; this is fixed in Orca 51.2 ([merge request 295](https://gitlab.gnome.org/GNOME/orca/-/merge_requests/295)).
* Orca 51.2 needs a display for `--approve-extension`, so the installer fails there without a graphical session, for example over SSH.
* Physical braille displays have not been tested systematically.

## Development

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
uv run --no-project --with ruff==0.16.4 ruff check src tests tools orca_extension
uv run --no-project --with mypy==1.19.1 mypy src
python3 tools/build-release.py
```

The release build needs the native BRLTTY driver in `dist/native/`; see [native/README.md](native/README.md).
It writes the `.run` installer, a ZIP with a file manifest and `dist/SHA256SUMS`; identical inputs give byte-identical output.
The installer checks archive and file checksums before running, limits file count and size and rejects path escapes and symbolic links.

The FreeRDP add-in is packaged separately: `native/orca-remote-freerdp.spec` builds an RPM from `native/freerdp_dvc.c` and `COPYING`.
It must be rebuilt when the library version of FreeRDP changes.

`tools/test-speech-path.py` tests speech from the output module to the local synthesizer without RDP; `tools/test-orca-voices.py` adds Orca's own speech code and both extensions.
`tools/test-speech-dispatcher.py` tests the module against a real Speech Dispatcher daemon and a local test peer.
`tools/test-braille-driver.py` tests the native BRLTTY and BrlAPI path.
`tools/test-client-channel.py` tests a whole connection through xrdp and FreeRDP; it creates accounts and must only run in a disposable container.
The tests in `tests/test_session_chain.py` are skipped unless `ORCA_REMOTE_TEST_DISPLAY` names a separate X display with a window manager.
The `tools/live-*` scripts are for test accounts with a running RDP session.

The protocol is specified in [docs/protokoll.md](docs/protokoll.md) (in German).
`tests/protocol/` holds its machine-readable examples, which every implementation can use for its tests.
How RD Access Orca Mod handles the protocol is described in [its documentation](https://github.com/helmsaccess/rdAccess/blob/orca-mod/docs/linux-interoperability.md).
