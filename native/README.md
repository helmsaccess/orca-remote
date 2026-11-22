# Native braille driver

`braille.c` is a BRLTTY braille driver built against BRLTTY's documented driver interface.
Orca keeps using the real BrlAPI: translation, contracted braille, focus, cursor, indicators and routing stay in Orca and BRLTTY.
The driver does not replace Orca objects and does not imitate a physical device.

The braille bridge, a Python process in the user session, opens `NVDA-BRAILLE` through xrdp.
Once the display size is known, it offers a private Unix socket.
The driver checks the socket path and the peer credentials (`SO_PEERCRED`) for the same user and refuses root.

Socket protocol:

* Handshake: `ORB1`, then columns and rows as two little-endian `uint16`; at most 512 cells and 16 rows.
* Output: `D`, the cell count as `uint16`, then raw ISO 11548-1 cells.
* Input: `K`, an opcode (`uint8`) and an argument (`uint16`).
  Only listed navigation, routing, the eight dot bits and basic keys are accepted; arbitrary BRLTTY commands cannot be sent.

All operations have time limits.
A change of channel or display size restarts the driver; the bridge discards old display content on reconnection.

BRLTTY 6.9.1 does not offer per-user BrlAPI sockets under `XDG_RUNTIME_DIR`.
For this version, a BrlAPI server bound only to `127.0.0.1` with a private key file is used.
The system BRLTTY service, public ports and other devices are not touched.
Braille input uses BRLTTY's official AT-SPI2 screen driver.

References: [BRLTTY driver interface](https://brltty.app/doc/Manual-BrlAPI/English/BrlAPI-6.html), [BRLTTY 6.9.1](https://github.com/brltty/brltty/tree/BRLTTY-6.9.1), in particular `Headers/brl_driver.h`, `Programs/cmd_input.c` and `Drivers/Screen/AtSpi2/screen.c`.

## Building

Configure the official BRLTTY 6.9.1 source tree with its normal build tools on the target distribution.
It is only used for building; BRLTTY is not installed or replaced.
Then run:

```sh
python3 tools/build-braille-driver.py --sdk /path/to/configured/brltty-6.9.1
```

The script checks the version and writes `dist/native/libbrlttybnr.so` and `build.json` with its SHA-256.
It downloads nothing and needs no root rights.
Another BRLTTY ABI needs its own adaptation and tests.
