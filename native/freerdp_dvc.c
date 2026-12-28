/* Orca Remote: FreeRDP dynamic virtual channel add-in for the client role.
 * SPDX-License-Identifier: GPL-2.0-or-later
 *
 * Accepts the rdAccess channels NVDA-SPEECH and NVDA-BRAILLE in a FreeRDP 3
 * client and bridges each one to the Orca Remote client process of the same
 * user through a Unix socket under $XDG_RUNTIME_DIR/orca-remote/.  Like
 * rd_pipe for mstsc, it sends XON (0x11) to the server when the local process
 * is connected and XOFF (0x13) when it goes away.  The data itself is passed
 * through unchanged; the protocol is validated by the client process.
 *
 * Load with: xfreerdp /dvc:orca-remote ...
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <unistd.h>

#include <winpr/stream.h>
#include <freerdp/dvc.h>
#include <freerdp/channels/log.h>

#define TAG CHANNELS_TAG("orca-remote.client")
#define ADDIN_NAME "orca-remote"
#define MSG_XON 0x11
#define MSG_XOFF 0x13
#define READ_CHUNK 65536
#define SEND_TIMEOUT_SECONDS 2

struct channel_spec {
  const char *name;
  const char *socket;
};

static const struct channel_spec CHANNELS[] = {
    {"NVDA-SPEECH", "client-speech.sock"},
    {"NVDA-BRAILLE", "client-braille.sock"},
};
#define CHANNEL_COUNT (sizeof(CHANNELS) / sizeof(CHANNELS[0]))

typedef struct {
  IWTSVirtualChannelCallback iface;
  IWTSVirtualChannel *channel;
  const struct channel_spec *spec;
  int fd;
  pthread_t reader;
  int reader_started;
  pthread_mutex_t lock; /* guards closing and every channel->Write */
  int closing;
} BridgeChannel;

typedef struct {
  IWTSListenerCallback iface;
  const struct channel_spec *spec;
} BridgeListener;

typedef struct {
  IWTSPlugin iface;
  IWTSVirtualChannelManager *manager;
  BridgeListener listeners[CHANNEL_COUNT];
  IWTSListener *handles[CHANNEL_COUNT];
  int initialized;
} BridgePlugin;

/* Connect to the client process.  The directory and the socket must belong to
 * this user and the directory must not be accessible to others; the accepting
 * process must run as the same user.  Never as root. */
static int connect_client(const struct channel_spec *spec) {
  const char *runtime = getenv("XDG_RUNTIME_DIR");
  char dir[PATH_MAX];
  struct sockaddr_un address;
  struct stat info;
  struct ucred peer;
  socklen_t peer_size = sizeof(peer);
  struct timeval timeout = {SEND_TIMEOUT_SECONDS, 0};
  uid_t uid = getuid();
  int fd;

  if (uid == 0 || geteuid() == 0 || !runtime || runtime[0] != '/')
    return -1;
  if (snprintf(dir, sizeof(dir), "%s/orca-remote", runtime) >= (int)sizeof(dir))
    return -1;
  if (lstat(dir, &info) != 0 || !S_ISDIR(info.st_mode) || info.st_uid != uid ||
      (info.st_mode & 077) != 0)
    return -1;
  memset(&address, 0, sizeof(address));
  address.sun_family = AF_UNIX;
  if (snprintf(address.sun_path, sizeof(address.sun_path), "%s/%s", dir, spec->socket) >=
      (int)sizeof(address.sun_path))
    return -1;
  if (lstat(address.sun_path, &info) != 0 || !S_ISSOCK(info.st_mode) || info.st_uid != uid)
    return -1;
  fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
  if (fd < 0)
    return -1;
  if (setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout)) != 0 ||
      connect(fd, (struct sockaddr *)&address, sizeof(address)) != 0 ||
      getsockopt(fd, SOL_SOCKET, SO_PEERCRED, &peer, &peer_size) != 0 ||
      peer_size != sizeof(peer) || peer.uid != uid) {
    close(fd);
    return -1;
  }
  return fd;
}

static int send_all(int fd, const BYTE *data, size_t size) {
  while (size > 0) {
    ssize_t sent = send(fd, data, size, MSG_NOSIGNAL);
    if (sent < 0 && errno == EINTR)
      continue;
    if (sent <= 0)
      return -1;
    data += sent;
    size -= (size_t)sent;
  }
  return 0;
}

/* Write to the server unless the channel is being closed.  Returns 0 when the
 * data was handed to FreeRDP. */
static int channel_write(BridgeChannel *bridge, const BYTE *data, ULONG size) {
  int result = -1;
  pthread_mutex_lock(&bridge->lock);
  if (!bridge->closing &&
      bridge->channel->Write(bridge->channel, size, data, NULL) == CHANNEL_RC_OK)
    result = 0;
  pthread_mutex_unlock(&bridge->lock);
  return result;
}

static void *reader_main(void *argument) {
  BridgeChannel *bridge = argument;
  BYTE *buffer = malloc(READ_CHUNK);
  const BYTE xoff = MSG_XOFF;

  while (buffer) {
    struct pollfd poller = {bridge->fd, POLLIN, 0};
    ssize_t size;
    if (poll(&poller, 1, -1) < 0) {
      if (errno == EINTR)
        continue;
      break;
    }
    size = recv(bridge->fd, buffer, READ_CHUNK, 0);
    if (size < 0 && errno == EINTR)
      continue;
    if (size <= 0 || channel_write(bridge, buffer, (ULONG)size) != 0)
      break;
  }
  free(buffer);
  /* The local process is gone.  Tell the server like rd_pipe does; closing
   * the channel stays with the server and FreeRDP's own thread. */
  channel_write(bridge, &xoff, 1);
  shutdown(bridge->fd, SHUT_RDWR);
  return NULL;
}

static UINT bridge_on_open(IWTSVirtualChannelCallback *callback) {
  BridgeChannel *bridge = (BridgeChannel *)callback;
  const BYTE xon = MSG_XON;
  if (channel_write(bridge, &xon, 1) != 0)
    return CHANNEL_RC_OK;
  if (pthread_create(&bridge->reader, NULL, reader_main, bridge) == 0)
    bridge->reader_started = 1;
  else
    WLog_ERR(TAG, "%s: reader thread unavailable", bridge->spec->name);
  return CHANNEL_RC_OK;
}

static UINT bridge_on_data(IWTSVirtualChannelCallback *callback, wStream *data) {
  BridgeChannel *bridge = (BridgeChannel *)callback;
  size_t size = Stream_GetRemainingLength(data);
  if (size > 0 && send_all(bridge->fd, Stream_ConstPointer(data), size) != 0) {
    /* A stalled or vanished local process must not block FreeRDP.  The
     * reader thread sees the shutdown and reports XOFF. */
    shutdown(bridge->fd, SHUT_RDWR);
  }
  return CHANNEL_RC_OK;
}

static UINT bridge_on_close(IWTSVirtualChannelCallback *callback) {
  BridgeChannel *bridge = (BridgeChannel *)callback;
  pthread_mutex_lock(&bridge->lock);
  bridge->closing = 1;
  pthread_mutex_unlock(&bridge->lock);
  shutdown(bridge->fd, SHUT_RDWR);
  if (bridge->reader_started) {
    if (pthread_equal(bridge->reader, pthread_self()))
      pthread_detach(bridge->reader);
    else
      pthread_join(bridge->reader, NULL);
  }
  close(bridge->fd);
  pthread_mutex_destroy(&bridge->lock);
  WLog_INFO(TAG, "%s closed", bridge->spec->name);
  free(bridge);
  return CHANNEL_RC_OK;
}

static UINT bridge_on_new_channel(IWTSListenerCallback *callback, IWTSVirtualChannel *channel,
                                  BYTE *data, BOOL *accept,
                                  IWTSVirtualChannelCallback **channel_callback) {
  BridgeListener *listener = (BridgeListener *)callback;
  BridgeChannel *bridge;
  int fd;
  (void)data;

  *accept = FALSE;
  fd = connect_client(listener->spec);
  if (fd < 0) {
    /* Without a local client the server must see no channel, so the remote
     * NVDA keeps its own output instead of speaking into nothing. */
    WLog_INFO(TAG, "%s refused: no Orca Remote client process", listener->spec->name);
    return CHANNEL_RC_OK;
  }
  bridge = calloc(1, sizeof(*bridge));
  if (!bridge) {
    close(fd);
    return CHANNEL_RC_NO_MEMORY;
  }
  bridge->iface.OnDataReceived = bridge_on_data;
  bridge->iface.OnOpen = bridge_on_open;
  bridge->iface.OnClose = bridge_on_close;
  bridge->channel = channel;
  bridge->spec = listener->spec;
  bridge->fd = fd;
  pthread_mutex_init(&bridge->lock, NULL);
  *accept = TRUE;
  *channel_callback = &bridge->iface;
  WLog_INFO(TAG, "%s accepted", listener->spec->name);
  return CHANNEL_RC_OK;
}

static UINT plugin_initialize(IWTSPlugin *iface, IWTSVirtualChannelManager *manager) {
  BridgePlugin *plugin = (BridgePlugin *)iface;
  if (plugin->initialized)
    return CHANNEL_RC_OK;
  plugin->manager = manager;
  for (size_t i = 0; i < CHANNEL_COUNT; i++) {
    UINT status;
    plugin->listeners[i].iface.OnNewChannelConnection = bridge_on_new_channel;
    plugin->listeners[i].spec = &CHANNELS[i];
    status = manager->CreateListener(manager, CHANNELS[i].name, 0, &plugin->listeners[i].iface,
                                     &plugin->handles[i]);
    if (status != CHANNEL_RC_OK)
      return status;
  }
  plugin->initialized = 1;
  return CHANNEL_RC_OK;
}

static UINT plugin_terminated(IWTSPlugin *iface) {
  BridgePlugin *plugin = (BridgePlugin *)iface;
  if (plugin->manager && plugin->manager->DestroyListener) {
    for (size_t i = 0; i < CHANNEL_COUNT; i++)
      if (plugin->handles[i])
        plugin->manager->DestroyListener(plugin->manager, plugin->handles[i]);
  }
  free(plugin);
  return CHANNEL_RC_OK;
}

FREERDP_ENTRY_POINT(UINT VCAPITYPE DVCPluginEntry(IDRDYNVC_ENTRY_POINTS *entry_points)) {
  BridgePlugin *plugin;
  UINT status;
  if (entry_points->GetPlugin(entry_points, ADDIN_NAME))
    return CHANNEL_RC_ALREADY_INITIALIZED;
  plugin = calloc(1, sizeof(*plugin));
  if (!plugin)
    return CHANNEL_RC_NO_MEMORY;
  plugin->iface.Initialize = plugin_initialize;
  plugin->iface.Terminated = plugin_terminated;
  status = entry_points->RegisterPlugin(entry_points, ADDIN_NAME, &plugin->iface);
  if (status != CHANNEL_RC_OK)
    free(plugin);
  return status;
}
