/* Orca Remote: user-session BRLTTY driver for the NVDA RDP bridge.
 * SPDX-License-Identifier: GPL-2.0-or-later
 * Uses BRLTTY's documented braille driver interface; no Orca patches.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#include "prologue.h"
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <time.h>
#include <unistd.h>
#include "brl_driver.h"

#define REMOTE_MAX_CELLS 512
#define REMOTE_MAX_ROWS 16

struct BrailleDataStruct {
  int fd;
  size_t cells;
  unsigned char input[4];
  size_t input_used;
};

static int64_t milliseconds(void) {
  struct timespec now;
  if (clock_gettime(CLOCK_MONOTONIC, &now)) return -1;
  return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

/* A whole operation has one deadline, including short writes and EINTR. */
static int transfer(int fd, unsigned char *data, size_t size, int writing, int timeout) {
  int64_t now = milliseconds();
  if (now < 0) return 0;
  int64_t deadline = now + timeout;
  size_t used = 0;
  while (used < size) {
    now = milliseconds();
    if (now < 0 || now >= deadline) return 0;
    struct pollfd pollfd = {.fd = fd, .events = writing ? POLLOUT : POLLIN};
    int ready = poll(&pollfd, 1, (int)(deadline - now));
    if (ready < 0 && errno == EINTR) continue;
    if (ready <= 0 || (pollfd.revents & (POLLERR | POLLNVAL))) return 0;
    ssize_t count = writing
      ? send(fd, data + used, size - used, MSG_NOSIGNAL)
      : recv(fd, data + used, size - used, 0);
    if (count < 0 && (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)) continue;
    if (count <= 0) return 0;
    used += (size_t)count;
  }
  return 1;
}

static int brl_construct(BrailleDisplay *brl, char **parameters, const char *device) {
  (void)parameters;
  if (!geteuid() || !device || device[0] != '/') return 0;
  struct stat info;
  if (lstat(device, &info) || !S_ISSOCK(info.st_mode) || info.st_uid != geteuid()) return 0;
  struct sockaddr_un address = {.sun_family = AF_UNIX};
  size_t length = strlen(device);
  if (length >= sizeof(address.sun_path)) return 0;
  memcpy(address.sun_path, device, length + 1);
  int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
  if (fd < 0) return 0;
  int result = connect(fd, (struct sockaddr *)&address, sizeof(address));
  if (result < 0) {
    if (errno != EINPROGRESS) goto fail;
    struct pollfd pollfd = {.fd = fd, .events = POLLOUT};
    int error = 0;
    socklen_t size = sizeof(error);
    if (poll(&pollfd, 1, 1000) <= 0 || getsockopt(fd, SOL_SOCKET, SO_ERROR, &error, &size) || error) goto fail;
  }
  struct ucred credentials;
  socklen_t credential_size = sizeof(credentials);
  if (getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &credentials, &credential_size)
      || credential_size != sizeof(credentials) || credentials.uid != geteuid()) goto fail;
  unsigned char hello[8];
  if (!transfer(fd, hello, sizeof(hello), 0, 1000) || memcmp(hello, "ORB1", 4)) goto fail;
  unsigned int columns = (unsigned int)hello[4] | ((unsigned int)hello[5] << 8);
  unsigned int rows = (unsigned int)hello[6] | ((unsigned int)hello[7] << 8);
  if (!columns || !rows || rows > REMOTE_MAX_ROWS || columns > REMOTE_MAX_CELLS / rows) goto fail;
  BrailleData *data = calloc(1, sizeof(*data));
  if (!data) goto fail;
  data->fd = fd;
  data->cells = columns * rows;
  brl->data = data;
  brl->textColumns = columns;
  brl->textRows = rows;
  brl->statusColumns = 0;
  brl->statusRows = 0;
  brl->cellSize = 8;
  return 1;
fail:
  close(fd);
  return 0;
}

static void brl_destruct(BrailleDisplay *brl) {
  if (brl->data) {
    close(brl->data->fd);
    free(brl->data);
    brl->data = NULL;
  }
}

static int brl_writeWindow(BrailleDisplay *brl, const wchar_t *characters) {
  (void)characters;
  BrailleData *data = brl->data;
  if (!data || data->cells > REMOTE_MAX_CELLS) return 0;
  unsigned char frame[3 + REMOTE_MAX_CELLS];
  frame[0] = 'D';
  frame[1] = data->cells & 0xff;
  frame[2] = (data->cells >> 8) & 0xff;
  memcpy(frame + 3, brl->buffer, data->cells);
  return transfer(data->fd, frame, data->cells + 3, 1, 100);
}

static int brl_readCommand(BrailleDisplay *brl, KeyTableCommandContext context) {
  (void)context;
  BrailleData *data = brl->data;
  if (!data) return BRL_CMD_RESTARTBRL;
  ssize_t count = recv(data->fd, data->input + data->input_used,
                       sizeof(data->input) - data->input_used, MSG_DONTWAIT);
  if (count < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR)) return EOF;
  if (count <= 0) return BRL_CMD_RESTARTBRL;
  data->input_used += (size_t)count;
  if (data->input_used != sizeof(data->input)) return EOF;
  data->input_used = 0;
  if (data->input[0] != 'K') return BRL_CMD_RESTARTBRL;
  unsigned int argument = (unsigned int)data->input[2] | ((unsigned int)data->input[3] << 8);
  switch (data->input[1]) {
    case 1: if (!argument) return BRL_CMD_FWINLT; break;
    case 2: if (!argument) return BRL_CMD_FWINRT; break;
    case 3: if (!argument) return BRL_CMD_LNUP; break;
    case 4: if (!argument) return BRL_CMD_LNDN; break;
    case 5: if (argument < data->cells) return BRL_CMD_BLK(ROUTE) | BRL_ARG_SET(argument); break;
    case 6: if (!argument) return BRL_CMD_HOME; break;
    case 7: if (argument <= 255) return BRL_CMD_BLK(PASSDOTS) | BRL_ARG_SET(argument); break;
    case 8:
      switch (argument) {
        case 1: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_ENTER;
        case 2: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_TAB;
        case 3: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_BACKSPACE;
        case 4: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_ESCAPE;
        case 5: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_CURSOR_LEFT;
        case 6: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_CURSOR_RIGHT;
        case 7: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_CURSOR_UP;
        case 8: return BRL_CMD_BLK(PASSKEY) | BRL_KEY_CURSOR_DOWN;
      }
      break;
  }
  return BRL_CMD_RESTARTBRL;
}
