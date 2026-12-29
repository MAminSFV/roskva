// SPDX-FileCopyrightText: 2026 M. Amin Safavi
// SPDX-License-Identifier: Apache-2.0
// Linux ELF adapter for the C service typesupport used by Lyrical rclpy.
// Only the private publisher created by rcl_client_configure_service_introspection
// is eligible. An ordinary publisher with the same topic name is never inspected.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <inttypes.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#include "rcl/client.h"
#include "rcl/publisher.h"
#include "service_msgs/msg/detail/service_event_info__struct.h"

enum { MAX_SERVICES = 64, MAX_CLIENT_PUBLISHERS = 256, MAX_NAME = 255 };
static const char event_suffix[] = "/_service_event";

struct selection {
  size_t domain;
  char service[MAX_NAME + 1];
  char topic[MAX_NAME + sizeof(event_suffix)];
  int64_t expires;
};

struct publisher_slot {
  _Atomic(const rcl_publisher_t *) publisher;
  int selection;
};

static struct selection selections[MAX_SERVICES];
static struct publisher_slot slots[MAX_CLIENT_PUBLISHERS];
static size_t num_services;
static _Atomic(size_t) used_slots;
static bool stopped;
static int output = -1;
static _Atomic(pid_t) owner;
static _Atomic(uint64_t) drops;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;

struct configuring_client {
  const rosidl_message_type_support_t *event_type;
  int selection;
};
static _Thread_local struct configuring_client configuring;

static __typeof__(&rcl_client_configure_service_introspection) next_configure;
static __typeof__(&rcl_publisher_init) next_init;
static __typeof__(&rcl_publisher_fini) next_fini;
static __typeof__(&rcl_publish) next_publish;

__attribute__((constructor)) static void resolve_rcl(void)
{
  // Direct calls to RCL getters also retain librcl as a DT_NEEDED dependency.
  next_configure = dlsym(RTLD_NEXT, "rcl_client_configure_service_introspection");
  next_init = dlsym(RTLD_NEXT, "rcl_publisher_init");
  next_fini = dlsym(RTLD_NEXT, "rcl_publisher_fini");
  next_publish = dlsym(RTLD_NEXT, "rcl_publish");
}

static bool active(void)
{
  pid_t pid = atomic_load(&owner);
  return pid != 0 && pid == getpid();
}

int roskva_client_select(int fd, size_t domain, const char *service, int64_t expires_unix_s)
{
  if (!next_configure || !next_init || !next_fini || !next_publish ||
      fd < 0 || !service || service[0] != '/' || strlen(service) > MAX_NAME ||
      expires_unix_s < 0 || (atomic_load(&owner) && !active())) {
    return -1;
  }
  pthread_mutex_lock(&lock);
  int index = -1;
  if (!stopped && num_services < MAX_SERVICES && (output == -1 || fd == output)) {
    index = (int)num_services++;
    struct selection *s = &selections[index];
    s->domain = domain;
    s->expires = expires_unix_s;
    strcpy(s->service, service);
    snprintf(s->topic, sizeof(s->topic), "%s%s", service, event_suffix);
    output = fd;
    atomic_store(&owner, getpid());
  }
  pthread_mutex_unlock(&lock);
  return index;
}

uint64_t roskva_client_drops(void)
{
  return atomic_load(&drops);
}

void roskva_client_stop(void)
{
  if (!active()) {
    return;
  }
  pthread_mutex_lock(&lock);
  atomic_store(&owner, 0);
  output = -1;
  stopped = true;
  num_services = 0;
  for (size_t i = 0; i < MAX_CLIENT_PUBLISHERS; ++i) {
    atomic_store(&slots[i].publisher, NULL);
  }
  atomic_store(&used_slots, 0);
  pthread_mutex_unlock(&lock);
}

rcl_ret_t rcl_client_configure_service_introspection(
  rcl_client_t *client, rcl_node_t *node, rcl_clock_t *clock,
  const rosidl_service_type_support_t *type, const rcl_publisher_options_t options,
  rcl_service_introspection_state_t state)
{
  if (!next_configure) {
    return RCL_RET_ERROR;
  }
  int saved_errno = errno;
  struct configuring_client previous = configuring;
  configuring.event_type = NULL;
  if (active() && client && client->impl && node && node->impl &&
      type && type->typesupport_identifier && type->event_typesupport &&
      strcmp(type->typesupport_identifier, "rosidl_typesupport_c") == 0 &&
      state != RCL_SERVICE_INTROSPECTION_OFF) {
    size_t domain;
    const char *name = rcl_client_get_service_name(client);
    if (name && rcl_node_get_domain_id(node, &domain) == RCL_RET_OK) {
      pthread_mutex_lock(&lock);
      for (size_t i = 0; i < num_services; ++i) {
        if (domain == selections[i].domain && strcmp(name, selections[i].service) == 0) {
          configuring.event_type = type->event_typesupport;
          configuring.selection = (int)i;
          break;
        }
      }
      pthread_mutex_unlock(&lock);
    }
  }
  errno = saved_errno;
  rcl_ret_t result = next_configure(client, node, clock, type, options, state);
  configuring = previous;
  return result;
}

rcl_ret_t rcl_publisher_init(rcl_publisher_t *publisher, const rcl_node_t *node,
  const rosidl_message_type_support_t *type, const char *topic, const rcl_publisher_options_t *options)
{
  if (!next_init) {
    return RCL_RET_ERROR;
  }
  rcl_ret_t result = next_init(publisher, node, type, topic, options);
  int saved_errno = errno;
  if (result == RCL_RET_OK && configuring.event_type && type == configuring.event_type && active()) {
    const char *resolved = rcl_publisher_get_topic_name(publisher);
    pthread_mutex_lock(&lock);
    int index = configuring.selection;
    if ((size_t)index < num_services && resolved && strcmp(resolved, selections[index].topic) == 0) {
      size_t i = 0;
      while (i < MAX_CLIENT_PUBLISHERS && atomic_load(&slots[i].publisher)) {
        ++i;
      }
      if (i < MAX_CLIENT_PUBLISHERS) {
        slots[i].selection = index;
        atomic_store(&slots[i].publisher, publisher);
        if (i >= atomic_load(&used_slots)) {
          atomic_store(&used_slots, i + 1);
        }
      } else {
        atomic_fetch_add(&drops, 1);
      }
    }
    pthread_mutex_unlock(&lock);
  }
  errno = saved_errno;
  return result;
}

rcl_ret_t rcl_publisher_fini(rcl_publisher_t *publisher, rcl_node_t *node)
{
  if (!next_fini) {
    return RCL_RET_ERROR;
  }
  int saved_errno = errno;
  if (publisher && active()) {
    pthread_mutex_lock(&lock);
    size_t limit = atomic_load(&used_slots);
    for (size_t i = 0; i < limit; ++i) {
      if (atomic_load(&slots[i].publisher) == publisher) {
        atomic_store(&slots[i].publisher, NULL);
        break;
      }
    }
    pthread_mutex_unlock(&lock);
  }
  errno = saved_errno;
  return next_fini(publisher, node);
}

static void send_metadata(const struct publisher_slot *slot, const void *message)
{
  int index = slot->selection;
  int64_t expires = selections[index].expires;
  if (expires) {
    time_t now = time(NULL);
    if (now < 0 || now >= expires) {
      atomic_fetch_add(&drops, 1);
      return;
    }
  }
  // Every generated C service event begins with a ServiceEventInfo member.
  // Do not follow the request or response sequences that follow it.
  const service_msgs__msg__ServiceEventInfo *info = message;
  const char *phase;
  if (info->event_type == service_msgs__msg__ServiceEventInfo__REQUEST_SENT) {
    phase = "request";
  } else if (info->event_type == service_msgs__msg__ServiceEventInfo__RESPONSE_RECEIVED) {
    phase = "response";
  } else {
    return;
  }
  static const char hex[] = "0123456789abcdef";
  char gid[2 * sizeof(info->client_gid) + 1];
  for (size_t i = 0; i < sizeof(info->client_gid); ++i) {
    gid[2*i] = hex[info->client_gid[i] >> 4];
    gid[2*i+1] = hex[info->client_gid[i] & 15];
  }
  gid[sizeof(gid)-1] = '\0';
  int64_t stamp = (int64_t)info->stamp.sec * INT64_C(1000000000) + info->stamp.nanosec;
  char record[128];
  int n = snprintf(record, sizeof(record), "%d %s %s %" PRId64 " %" PRId64,
                   index, phase, gid, info->sequence_number, stamp);
  if (n < 0 || (size_t)n >= sizeof(record) ||
      send(output, record, (size_t)n, MSG_DONTWAIT | MSG_NOSIGNAL) != n) {
    atomic_fetch_add(&drops, 1);
  }
}

rcl_ret_t rcl_publish(const rcl_publisher_t *publisher, const void *message,
                      rmw_publisher_allocation_t *allocation)
{
  if (!next_publish) {
    return RCL_RET_ERROR;
  }
  rcl_ret_t result = next_publish(publisher, message, allocation);
  int saved_errno = errno;
  if (result == RCL_RET_OK && publisher && message && active()) {
    size_t limit = atomic_load(&used_slots);
    for (size_t i = 0; i < limit; ++i) {
      if (atomic_load(&slots[i].publisher) != publisher) {
        continue;
      }
      if (pthread_mutex_trylock(&lock) != 0) {
        atomic_fetch_add(&drops, 1);
      } else {
        if (atomic_load(&slots[i].publisher) == publisher) {
          send_metadata(&slots[i], message);
        }
        pthread_mutex_unlock(&lock);
      }
      break;
    }
  }
  errno = saved_errno;
  return result;
}
