/* hal_pc.c - psxnet HAL for a PC: the "serial port" is a TCP connection to netbridge.py --tcp-listen */
#ifdef _WIN32
#define _WIN32_WINNT 0x0600
#include <winsock2.h>
#include <windows.h>
typedef SOCKET sock_t;
#else
#define _DEFAULT_SOURCE
#define _POSIX_C_SOURCE 200809L
#include <sys/socket.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <arpa/inet.h>
#include <fcntl.h>
#include <unistd.h>
#include <time.h>
#include <errno.h>
typedef int sock_t;
#define INVALID_SOCKET (-1)
#define closesocket close
#endif
#include <stdio.h>
#include <stdlib.h>
#include "psxnet.h"

static sock_t s = INVALID_SOCKET;
const char *hal_host = "127.0.0.1";
int hal_port = 7001;
unsigned hal_seed = 1;

void hal_init(void)
{
    struct sockaddr_in a;
    int one = 1;
#ifdef _WIN32
    WSADATA w;
    u_long nb = 1;
    WSAStartup(MAKEWORD(2, 2), &w);
#endif
    for (;;)
    {
        s = socket(AF_INET, SOCK_STREAM, 0);
        a.sin_family = AF_INET;
        a.sin_port = htons((unsigned short)hal_port);
        a.sin_addr.s_addr = inet_addr(hal_host);
        if (connect(s, (struct sockaddr *)&a, sizeof(a)) == 0)
            break;
        closesocket(s);
#ifdef _WIN32
        Sleep(200);
#else
        usleep(200000);
#endif
    }
#ifdef HALDBG
    fprintf(stderr, "[%u] connected\n", hal_ticks());
#endif
    setsockopt(s, IPPROTO_TCP, TCP_NODELAY, (const char *)&one, sizeof(one));
#ifdef _WIN32
    ioctlsocket(s, FIONBIO, &nb);
#else
    fcntl(s, F_SETFL, O_NONBLOCK);
#endif
}

int hal_rx(nu8 *buf, int max)
{
    int n = recv(s, (char *)buf, max, 0);
    if (n == 0)
    {
        fprintf(stderr, "bridge closed the connection\n");
        exit(3);
    }
    return n > 0 ? n : 0;
}

int hal_tx_space(void)
{
    return 4096;
}

void hal_tx(const nu8 *buf, int len)
{
#ifdef HALDBG
    fprintf(stderr, "[%u] tx %d\n", hal_ticks(), len);
#endif
    while (len > 0)
    {
        int n = send(s, (const char *)buf, len, 0);
        if (n > 0) { buf += n; len -= n; }
    }
}

nu32 hal_ticks(void)
{
#ifdef _WIN32
    return (nu32)(GetTickCount64() * 60 / 1000);
#else
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (nu32)((unsigned long long)t.tv_sec * 60 + t.tv_nsec / 16666667);
#endif
}

void hal_idle(void)
{
#ifdef _WIN32
    Sleep(1);
#else
    usleep(1000);
#endif
}

nu32 hal_random(void)
{
    return (nu32)hal_seed * 2654435761u ^ (nu32)hal_ticks();
}
