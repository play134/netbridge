#ifndef _WIN32
#define _DEFAULT_SOURCE   /* usleep, com -std=c99 no Linux */
#endif
/*
 * nettest.c - end-to-end test of psxnet.c through netbridge.py.
 *
 * Plays a fake deterministic "game" made of several MiniLoops. Each frame mixes both players'
 * inputs into a state hash. If the netcode delivers the same inputs in the same order on both
 * sides, both processes print the same hashes; the per-frame checksum exchange also has to
 * stay quiet. Random frame times emulate the PS1 render loop.
 *
 *   nettest PORT SEED [loops] [maxframes] [desync_loop]
 */
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#include <windows.h>
#define msleep(x) Sleep(x)
#else
#include <unistd.h>
#define msleep(x) usleep((x) * 1000)
#endif
#include "psxnet.h"

extern const char *hal_host;
extern int hal_port;
extern unsigned hal_seed;

static int never(void) { return 0; }

static nu8 fold(nu32 h) { return (nu8)(h ^ (h >> 8) ^ (h >> 16) ^ (h >> 24)); }

int main(int argc, char **argv)
{
    nu8 my[NET_BLOBSIZE] = { 1, 2, 3, 0, 0xDE, 0xAD, 0xBE, 0xEF }, peer[NET_BLOBSIZE];
    int player, loops, maxframes, desync_loop, loop, f, r, i;
    nu32 state, total = 0;
    netinput_t local, in[2];

    if (argc < 3)
    {
        fprintf(stderr, "usage: nettest PORT SEED [loops] [maxframes] [desync_loop]\n");
        return 2;
    }
    hal_port = atoi(argv[1]);
    hal_seed = (unsigned)atoi(argv[2]);
    loops = argc > 3 ? atoi(argv[3]) : 3;
    maxframes = argc > 4 ? atoi(argv[4]) : 300;
    desync_loop = argc > 5 ? atoi(argv[5]) : -1;
    srand(hal_seed);
    my[0] = (nu8)hal_seed;  /* distinguishes the blobs */

    NET_Init();
    r = NET_Connect(never, my, peer, &player);
    printf("connected: player %d rtt %d vbl delay %d frames peer blob %02x..%02x\n",
           player, net_stats.rtt_vbl, net_stats.delay, peer[0], peer[7]);
    fflush(stdout);

    for (loop = 0; loop < loops; loop++)
    {
        NET_BeginLoop();
        state = 0x9E3779B9u * (loop + 1);
        for (f = 0; ; f++)
        {
            local.buttons = (nu16)rand();
            local.vbls = (nu8)(2 + rand() % 4);

            if (loop == desync_loop && f == 40 && player == 1)
                state ^= 0x55;      /* deliberate divergence: must be detected */

            r = NET_Frame(&local, fold(state), in);
            if (r != NET_OK)
            {
                printf("loop %d frame %d: net error %d\n", loop, f, r);
                fflush(stdout);
                NET_EndLoop(1);
                break;
            }
            for (i = 0; i < 2; i++)
                state = state * 1664525u + in[i].buttons * 31u + in[i].vbls * 7u + 1013904223u;

            /* deterministic exit, like a ticker returning ga_exit */
            if (f >= maxframes || (f > 60 && (state % 251u) == 0))
                break;
            msleep(10 + rand() % 40);
        }
        if (r == NET_OK)
            NET_EndLoop(0);
        printf("loop %d: frames %d hash %08x\n", loop, f, state);
        fflush(stdout);
        total = total * 31 + state;
    }
    printf("RESULT %08x stalls %u stall_vbls %u tx %u rx %u crc %u\n", total,
           net_stats.stalls, net_stats.stall_vbls, net_stats.packets_tx,
           net_stats.packets_rx, net_stats.crc_errors);
    return 0;
}
