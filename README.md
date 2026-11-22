# Orca Remote

Orca Remote lets the [Orca](https://orca.gnome.org/) screen reader on a Linux desktop speak and show braille through NVDA on a Windows computer, over an ordinary Remote Desktop (RDP) connection.
Orca's speech is sent as text and spoken by NVDA with your local Windows voice.
Braille cells and braille input travel over the same connection, so your local braille display works in the Linux session.
No additional network connection between Windows and Linux is needed.

On Windows, Orca Remote needs [RD Access Orca Mod](https://github.com/helmsaccess/rdAccess), a fork of [RDAccess](https://github.com/leonardder/rdAccess) by Leonard de Ruijter.
RDAccess provides the remote desktop channels, the protocol and the client integration that Orca Remote builds on.
Many thanks to Leonard de Ruijter for RDAccess and RD Pipe, and to the developers of Orca, Speech Dispatcher, BRLTTY and xrdp, on whose interfaces this project is built.

* Author: Emanuel Helms (<emanuel@helmsaccess.de>)
* Windows counterpart: [RD Access Orca Mod](https://github.com/helmsaccess/rdAccess)
* License: GNU General Public License, version 2 or later

## How it works

On the Linux server, in the session of the user who logs in through xrdp:

* A Speech Dispatcher output module, `orca-remote`, sends Orca's speech to NVDA over the RDP virtual channel `NVDA-SPEECH`.
  NVDA reports progress, completion and cancellation of every utterance back, so Orca's say all, interruption and index marks behave as with a local voice.
* An Orca extension switches Orca to remote speech once NVDA is ready, and back to the previous local voice when the connection is lost.
* A braille bridge uses Orca's normal BrlAPI path with a private BRLTTY instance and BRLTTY's AT-SPI2 screen driver.
  Translation, contracted braille and cursor come from Orca and BRLTTY; the finished cells go to NVDA over the virtual channel `NVDA-BRAILLE`.
  Panning, routing, braille dots and editing keys from the local display come back as input to Orca.

The channels are opened through xrdp's `libxrdpapi`.
Speech texts are not logged.

## Requirements

Linux server:

* Orca 51 (its extension interface is still marked experimental)
* Speech Dispatcher 0.12
* BRLTTY 6.9.1 with its Python bindings and the AT-SPI2 screen driver
* xrdp 0.10 with `libxrdpapi`
* Python 3.11 or later on x86_64

Tested on openSUSE Tumbleweed with Orca 51.1, Speech Dispatcher 0.12.1, BRLTTY 6.9.1, xrdp 0.10.6.1 and Python 3.13.

Windows client:

* NVDA 2026.1 or later with [RD Access Orca Mod](https://github.com/helmsaccess/rdAccess), client mode enabled
* The Windows Remote Desktop client (mstsc)

## Installation

Download `orca-remote-<version>-opensuse-x86_64.run` from the [releases](https://github.com/helmsaccess/orca-remote/releases) and compare it with `SHA256SUMS`.
Run it as the desktop user, inside the graphical session, without root rights:

```sh
chmod +x orca-remote-0.2.2-opensuse-x86_64.run
./orca-remote-0.2.2-opensuse-x86_64.run --check
./orca-remote-0.2.2-opensuse-x86_64.run
```

`--check` only checks the requirements.
Afterwards log out and log in again, so that Orca and Speech Dispatcher load the new components.
In Orca, choose Orca Remote as the speech synthesizer.

The installer only writes files of the current user:

* the Orca extension in `~/.local/share/orca/extensions/orca_remote_control`, approved through Orca's `--approve-extension`;
* a start wrapper for the Speech Dispatcher module in `~/.local/libexec/speech-dispatcher-modules/`;
* if the existing Speech Dispatcher configuration lists modules explicitly, a marked section in `~/.config/speech-dispatcher/speechd.conf`.

System packages, system Python, global configuration and the system BRLTTY service are not changed.
Previous versions of the files it manages are kept in `~/.local/state/orca-remote/install.json`.

To update, run a newer `.run` file the same way.
To remove Orca Remote:

```sh
./orca-remote-0.2.2-opensuse-x86_64.run --uninstall
```

Uninstalling revokes the extension approval, removes the installed files, restores files that existed before and switches Orca profiles that still use Orca Remote back to the saved local voice.

## Usage

* Orca Remote switches to remote speech when NVDA reports that it is ready and back to the local voice when the connection ends.
* While Orca Remote is the synthesizer, speech always goes to NVDA.
  A voice NVDA does not offer, for example the name of a local eSpeak voice, makes Orca speak with NVDA's current voice.
  An explicitly chosen other synthesizer in Orca is left alone, as RDAccess on Windows only takes over when its remote synthesizer is configured.
* Orca can choose from NVDA's voices when "Allow remote system to control driver settings" is enabled in RD Access Orca Mod.
* Orca+Shift+F12 switches to local speech and turns the automatic switching off.
  Commands for remote speech, remote braille and the connection status can be assigned in Orca's key bindings; the extension's settings cover automatic speech, remote braille and connection announcements.
* For local fallback speech, the Linux session needs working audio output of its own, for example xrdp's audio redirection.

BRLTTY 6.9.1 does not yet offer per-user BrlAPI sockets.
The braille bridge therefore runs a private BrlAPI server bound only to `127.0.0.1` with a private key file.

If xrdp is installed in another location, `ORCA_REMOTE_XRDP_LIBRARY` can name the absolute path of its `libxrdpapi.so`.
It must be set identically for the installer, Orca and Speech Dispatcher.

## Known limitations

* The login screen and the Windows secure desktop are not supported.
* Speech Dispatcher sound icons are rejected.
* mstsc does not reconnect automatically after a lost TCP connection, because xrdp 0.10.6.1 does not provide the RDP auto-reconnect feature; opening mstsc again reconnects.
* xrdp 0.10.6.1 can run out of dynamic channel slots after many reconnections; a fix is available in [xrdp pull request 3888](https://github.com/neutrinolabs/xrdp/pull/3888).
* Orca 51.1 can misplace selection marks in labelled fields with contracted braille; the fix is part of Orca's `gnome-51` branch ([merge request 295](https://gitlab.gnome.org/GNOME/orca/-/merge_requests/295)).
* Automated and live tests used virtual braille displays and recorded synthesizer events; physical braille displays have not been tested systematically.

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

`tools/test-speech-dispatcher.py` tests the module against a real Speech Dispatcher daemon and a local test peer.
`tools/test-braille-driver.py` tests the native BRLTTY and BrlAPI path.
The `tools/live-*` scripts are for test accounts with a running RDP session.

The protocol extensions used between Orca Remote and RD Access Orca Mod are described in [RD Access Orca Mod's documentation](https://github.com/helmsaccess/rdAccess/blob/orca-mod/docs/linux-interoperability.md).
