/* Linux 64-bit LE, 16 kHz duplex PCM. fd 0 is a private SOCK_SEQPACKET link.
 * M + played samples (LE64) + 320 samples, P + <=320 samples, X flush/ack.
 * No audio files, networking or motor access. Use the image's runtime ABIs. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

enum { N = 320, RATE = 16000, HISTORY = 16 };
typedef struct _snd_pcm pcm;
typedef struct SpeexEchoState_ echo;
static int (*pcm_open)(pcm **, const char *, int, int);
static int (*pcm_set_params)(pcm *, int, int, unsigned, unsigned, int, unsigned);
static int (*pcm_close)(pcm *);
static int (*pcm_drop)(pcm *);
static int (*pcm_prepare)(pcm *);
static int (*pcm_start)(pcm *);
static int (*pcm_delay)(pcm *, long *);
static long (*pcm_readi)(pcm *, void *, unsigned long);
static long (*pcm_writei)(pcm *, const void *, unsigned long);
static echo *(*echo_init)(int, int);
static int (*echo_ctl)(echo *, int, void *);
static void (*echo_process)(echo *, const int16_t *, const int16_t *, int16_t *);
static void (*echo_reset)(echo *);
static void (*echo_destroy)(echo *);

static void load_audio(void)
{
    void *a = dlopen("libasound.so.2", RTLD_NOW | RTLD_LOCAL);
    void *s = dlopen("libspeexdsp.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!a || !s) exit(2);
#define LOAD(lib, fn, name) do { fn = dlsym(lib, name); if (!fn) exit(2); } while (0)
#define ALSA(fn) LOAD(a, fn, "snd_" #fn)
    ALSA(pcm_open);
    ALSA(pcm_set_params);
    ALSA(pcm_close);
    ALSA(pcm_drop);
    ALSA(pcm_prepare);
    ALSA(pcm_start);
    ALSA(pcm_delay);
    ALSA(pcm_readi);
    ALSA(pcm_writei);
    LOAD(s, echo_init, "speex_echo_state_init");
    LOAD(s, echo_ctl, "speex_echo_ctl");
    LOAD(s, echo_process, "speex_echo_cancellation");
    LOAD(s, echo_reset, "speex_echo_state_reset");
    LOAD(s, echo_destroy, "speex_echo_state_destroy");
}

/* The DAC queue also contains silence. Only acknowledge actual reply samples. */
struct timeline {
    uint64_t frames, samples;
    unsigned short used[HISTORY];
};

static uint64_t progress(const struct timeline *t, uint64_t delay)
{
    uint64_t n = t->samples;
    for (uint64_t i = t->frames; i && delay; --i) {
        unsigned used = t->used[(i-1) % HISTORY];
        unsigned played = delay < N ? N - delay : 0;
        if (used > played) n -= used - played;
        delay -= delay < N ? delay : N;
    }
    return n;
}

static int run(pcm *in, pcm *out, echo *ec, unsigned channels)
{
    struct timeline clock = {0};
    int16_t stereo[N * 2], mic[N], ref[N] = {0}, clean[N];
    unsigned char msg[9 + 2*N], command[1 + 2*N];
    for (;;) {
        if (pcm_readi(in, stereo, N) != N) return 4;
        for (int i = 0; i < N; ++i) mic[i] = stereo[channels*i + channels - 1];
        echo_process(ec, mic, ref, clean);

        long delay = 0;
        if (clock.frames && (pcm_delay(out, &delay) < 0 || delay < 0 ||
                            delay > HISTORY*N)) return 5;
        uint64_t played = progress(&clock, delay);
        msg[0] = 'M';
        memcpy(msg+1, &played, 8);
        memcpy(msg+9, clean, sizeof(clean));
        if (send(0, msg, sizeof(msg), MSG_DONTWAIT | MSG_NOSIGNAL) != sizeof(msg))
            return 6;

        /* Read at most one response per tick. A late network never stalls ALSA. */
        ssize_t len = recv(0, command, sizeof(command), MSG_DONTWAIT | MSG_TRUNC);
        if (len == 0) return 0;
        if (len == 1 && command[0] == 'X') {
            if (pcm_drop(out) < 0 || pcm_prepare(out) < 0) return 5;
            echo_reset(ec);
            memset(&clock, 0, sizeof(clock));
            msg[0] = 'X';
            if (send(0, msg, 9, MSG_DONTWAIT | MSG_NOSIGNAL) != 9) return 6;
            len = -1;
        }
        unsigned n = 0;
        memset(ref, 0, sizeof(ref));
        if (len > 0) {
            if (command[0] != 'P' || len > (ssize_t)sizeof(command) || !(len & 1))
                return 7;
            n = (len - 1) / 2;
            memcpy(ref, command+1, n*2);
        }
        if (pcm_writei(out, ref, N) != N) return 5;
        clock.used[clock.frames++ % HISTORY] = n;
        clock.samples += n;
    }
}

int main(void)
{
#ifdef EASYDUCK_MEDIA_M2
    const char *capture = getenv("EASYDUCK_M2_CAPTURE");
    const char *playback = getenv("EASYDUCK_M2_PLAYBACK");
    if (!capture || !*capture) capture = "default";
    if (!playback || !*playback) playback = "easyduck_speaker";
    const unsigned channels = 1, resample = 1;
#else
    /* LushanPi Lite's onboard microphone is connected to the right channel. */
    const char *capture = "hw:0,0", *playback = "plughw:0,0";
    const unsigned channels = 2, resample = 0;
#endif
    load_audio();
    pcm *in = NULL, *out = NULL;
    int rate = RATE, rc = 3;
    echo *ec = echo_init(N, RATE / 5);
    if (!ec || echo_ctl(ec, 24 /* SPEEX_ECHO_SET_SAMPLING_RATE */, &rate)) return 2;
    /* S16_LE, RW_INTERLEAVED, 16 kHz. ALSA plug handles M2 capture format. */
    if (!pcm_open(&in, capture, 1, 0) &&
        !pcm_set_params(in, 2, 3, channels, RATE, resample, 80000) &&
        !pcm_open(&out, playback, 0, 0) &&
        !pcm_set_params(out, 2, 3, 1, RATE, 1, 60000) &&
        /* A one-period read is smaller than the capture start threshold. */
        !pcm_start(in))
        rc = run(in, out, ec, channels);
    if (out) { pcm_drop(out); pcm_close(out); }
    if (in) pcm_close(in);
    echo_destroy(ec);
    return rc;
}
