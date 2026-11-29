"""OS socket operations used by the hosted H0 TCP module."""


TCP_OPERATIONS = {
    "tcp_listen": ((2, (), ()), "(uint64_t port, uint64_t public_bind)", """
    if (port > 65535 || public_bind > 1 || !nb_tcp_start()) return UINT64_MAX;
    nb_socket server = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (server == NB_BAD_SOCKET) return UINT64_MAX;
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_port = htons((uint16_t)port);
    address.sin_addr.s_addr = htonl(public_bind ? INADDR_ANY : INADDR_LOOPBACK);
#if !defined(_WIN32)
    int reuse = 1;
    (void)setsockopt(server, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
#endif
    if (bind(server, (const struct sockaddr *)&address, sizeof(address)) ||
        listen(server, SOMAXCONN)) {
        nb_tcp_close(server);
        return UINT64_MAX;
    }
    return (uint64_t)server;
"""),
    "tcp_port": ((1, (), ()), "(uint64_t handle)", """
    nb_socket server = nb_tcp_handle(handle);
    if (server == NB_BAD_SOCKET) return UINT64_MAX;
    struct sockaddr_in address = {0};
    nb_socket_length length = sizeof(address);
    if (getsockname(server, (struct sockaddr *)&address, &length) ||
        address.sin_family != AF_INET) return UINT64_MAX;
    return ntohs(address.sin_port);
"""),
    "tcp_connect": ((2, (), ()), "(uint64_t ip, uint64_t port)", """
    if (!ip || ip > UINT32_MAX || !port || port > UINT16_MAX || !nb_tcp_start())
        return UINT64_MAX;
    nb_socket client = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    if (client == NB_BAD_SOCKET) return UINT64_MAX;
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_port = htons((uint16_t)port);
    address.sin_addr.s_addr = htonl((uint32_t)ip);
#if defined(SO_NOSIGPIPE) && !defined(MSG_NOSIGNAL)
    int enabled = 1;
    if (setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled))) {
        nb_tcp_close(client);
        return UINT64_MAX;
    }
#endif
    if (connect(client, (const struct sockaddr *)&address, sizeof(address))) {
        nb_tcp_close(client);
        return UINT64_MAX;
    }
    return (uint64_t)client;
"""),
    "tcp_accept": ((1, (), ()), "(uint64_t handle)", """
    nb_socket server = nb_tcp_handle(handle);
    if (server == NB_BAD_SOCKET) return UINT64_MAX;
    nb_socket client;
    do {
        client = accept(server, NULL, NULL);
    } while (client == NB_BAD_SOCKET && nb_tcp_interrupted());
    if (client == NB_BAD_SOCKET) return UINT64_MAX;
#if defined(SO_NOSIGPIPE) && !defined(MSG_NOSIGNAL)
    int enabled = 1;
    if (setsockopt(client, SOL_SOCKET, SO_NOSIGPIPE, &enabled, sizeof(enabled))) {
        nb_tcp_close(client);
        return UINT64_MAX;
    }
#endif
    return (uint64_t)client;
"""),
    "tcp_read": ((2, (1,), (1,)), "(uint64_t handle, unsigned char *data, uint64_t size)", """
    nb_socket client = nb_tcp_handle(handle);
    if (client == NB_BAD_SOCKET) return UINT64_MAX;
    if (!size) return 0;
    int count;
    do {
        count = recv(client, (char *)data, nb_tcp_size(size), 0);
    } while (count < 0 && nb_tcp_interrupted());
    return count < 0 ? UINT64_MAX : (uint64_t)count;
"""),
    "tcp_write": ((2, (1,), ()), "(uint64_t handle, const unsigned char *data, uint64_t size)", """
    nb_socket client = nb_tcp_handle(handle);
    if (client == NB_BAD_SOCKET) return UINT64_MAX;
    if (!size) return 0;
    int count;
    do {
        count = send(client, (const char *)data, nb_tcp_size(size), NB_TCP_SEND_FLAGS);
    } while (count < 0 && nb_tcp_interrupted());
    return count < 0 ? UINT64_MAX : (uint64_t)count;
"""),
    "tcp_write_pair": ((3, (1, 2), ()), """(uint64_t handle,
    const unsigned char *left, uint64_t left_size,
    const unsigned char *right, uint64_t right_size)""", """
    nb_socket client = nb_tcp_handle(handle);
    if (client == NB_BAD_SOCKET) return UINT64_MAX;
    if (!left_size) {
        left = right;
        left_size = right_size;
        right_size = 0;
    }
    if (!left_size) return 0;
    int first = nb_tcp_size(left_size);
    int second = nb_tcp_size(right_size);
    if (second > INT_MAX - first) second = INT_MAX - first;
#if defined(_WIN32)
    WSABUF buffers[2] = {{(ULONG)first, (char *)left}, {(ULONG)second, (char *)right}};
    DWORD count;
    int status;
    do {
        status = WSASend(client, buffers, second ? 2 : 1, &count, 0, NULL, NULL);
    } while (status < 0 && nb_tcp_interrupted());
    return status < 0 ? UINT64_MAX : (uint64_t)count;
#else
    struct iovec buffers[2] = {{(void *)left, (size_t)first}, {(void *)right, (size_t)second}};
    struct msghdr message = {0};
    message.msg_iov = buffers;
    message.msg_iovlen = second ? 2 : 1;
    ssize_t count;
    do {
        count = sendmsg(client, &message, NB_TCP_SEND_FLAGS);
    } while (count < 0 && nb_tcp_interrupted());
    return count < 0 ? UINT64_MAX : (uint64_t)count;
#endif
"""),
    "tcp_close": ((1, (), ()), "(uint64_t handle)", """
    nb_socket sock = nb_tcp_handle(handle);
    return sock == NB_BAD_SOCKET || nb_tcp_close(sock) ? UINT64_MAX : 0;
"""),
}

TCP = """\
#include <limits.h>
#if defined(_WIN32)
#include <winsock2.h>
#include <windows.h>
typedef SOCKET nb_socket;
typedef int nb_socket_length;
#define NB_BAD_SOCKET INVALID_SOCKET
#define nb_tcp_close closesocket
static BOOL CALLBACK nb_tcp_initialize(PINIT_ONCE once, PVOID arg, PVOID *context) {
    (void)once; (void)arg; (void)context;
    WSADATA data;
    return WSAStartup(MAKEWORD(2, 2), &data) == 0;
}
static int nb_tcp_start(void) {
    static INIT_ONCE once = INIT_ONCE_STATIC_INIT;
    return InitOnceExecuteOnce(&once, nb_tcp_initialize, NULL, NULL);
}
static int nb_tcp_interrupted(void) { return WSAGetLastError() == WSAEINTR; }
static nb_socket nb_tcp_handle(uint64_t handle) {
    return handle < UINTPTR_MAX ? (nb_socket)handle : NB_BAD_SOCKET;
}
#else
#include <netinet/in.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <unistd.h>
typedef int nb_socket;
typedef socklen_t nb_socket_length;
#define NB_BAD_SOCKET (-1)
#define nb_tcp_close close
static int nb_tcp_start(void) { return 1; }
static int nb_tcp_interrupted(void) { return errno == EINTR; }
static nb_socket nb_tcp_handle(uint64_t handle) {
    return handle <= INT_MAX ? (nb_socket)handle : NB_BAD_SOCKET;
}
#endif
#ifdef MSG_NOSIGNAL
#define NB_TCP_SEND_FLAGS MSG_NOSIGNAL
#else
#define NB_TCP_SEND_FLAGS 0
#endif
static int nb_tcp_size(uint64_t len) { return len > INT_MAX ? INT_MAX : (int)len; }
"""
