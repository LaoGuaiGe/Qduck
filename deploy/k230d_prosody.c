/* EasyDuck B+ : causal motion from the current 16 kHz mono playback stream.
 * One state per stream, owned by the analysis worker. No PCM lookahead, heap,
 * libc, clocks or robot interfaces. All output angles are policy degrees.
 */
typedef __SIZE_TYPE__ size_t;
typedef __INT16_TYPE__ int16_t;
#ifdef _WIN32
#define API __declspec(dllexport)
int _fltused = 0;
int _DllMainCRTStartup(void *instance, unsigned reason, void *reserved) {
    (void)instance; (void)reason; (void)reserved;
    return 1;
}
#else
#define API __attribute__((visibility("default")))
#endif

/* A short low-pass and decimation by four precede normalized correlation.
 * Compare the newest 24 ms with the previous waveform at each candidate lag.
 * The 40 ms history ends at the current frame and adds no buffering delay.
 */
enum { HISTORY = 160, WINDOW = 96, MIN_LAG = 10, MAX_LAG = 57 };
typedef struct {
    float phase[3];          /* cycles, never reset at phrase boundaries */
    float focus, tilt;       /* remembered posture, not an output command */
    float register_hz, level;
} Memory;
typedef struct {
    Memory memory;
    float samples[HISTORY];
    float dec_sum, dc, filtered;
    int dec_n, count;
    float prev_hz, pitch, mid_pitch, trend;
    float envelope, accent, drive, speed;
    float rest_ms, phrase, pos[3];
    int speaking;
} State;

static float clip(float x, float lo, float hi) {
    return x < lo ? lo : (x > hi ? hi : x);
}
static float absf(float x) { return x < 0.f ? -x : x; }
static float unit(float x) { return clip(x, 0.f, 1.f); }
static float bipolar(float x) { return clip(x, -1.f, 1.f); }
static float follow(float x, float target, float alpha) {
    return x + alpha * (target - x);
}
/* Quarter-wave polynomial, evaluated on [-pi/2, pi/2]. */
static float wave(float phase) {
    float x = phase > .75f ? phase - 1.f : (phase > .25f ? .5f - phase : phase);
    x *= 6.28318530718f;
    float z = x*x;
    return x * (1.f + z * (-.16666667f + z * (.008333333f
                  + z * (-.0001984127f + z * .00000275573f))));
}

API size_t prosody_size(void) { return sizeof(State); }

/* hard=1 for repeatable replay. A >1 session seed varies only the initial
 * phases. A soft reset (0) can follow a cut, dropped packet or new answer.
 * Keep only slow context. No residual samples or displacement.
 */
API void prosody_reset(void *state, int hard) {
    if (!state) return;
    State *s = state;
    volatile unsigned char *p = state;
    for (size_t i = hard ? 0 : sizeof(Memory); i < sizeof(State); ++i) p[i] = 0;
    if (hard) s->memory.level = 1550.f;
    if (hard > 1) {
        /* Spread successive session ids over both directions. Start within
         * 21 degrees of a zero crossing, with no initial displacement. */
        unsigned seed = (unsigned)(hard - 1) * 2654435769u;
        for (int i = 0; i < 3; ++i) {
            unsigned byte = (seed >> (8*i)) & 255u;
            s->memory.phase[i] = (byte & 128u ? .5f : 0.f) + .00045f*(byte & 127u);
        }
    }
    s->speed = 1.f;
}

static float collect(State *s, const int16_t *pcm, int n) {
    int add = (s->dec_n + n) / 4;
    int keep = s->count;
    if (keep + add > HISTORY) {
        int skip = keep + add - HISTORY;
        keep -= skip;
        for (int j = 0; j < keep; ++j) s->samples[j] = s->samples[j + skip];
    }
    float power = 0.f;
    for (int j = 0; j < n; ++j) {
        float x = pcm[j];
        power += x*x;
        s->dec_sum += .25f*x;
        if (++s->dec_n == 4) {
            s->dc = follow(s->dc, s->dec_sum, .085f);
            s->filtered = follow(s->filtered, s->dec_sum - s->dc, .67f);
            s->samples[keep++] = s->filtered;
            s->dec_n = 0;
            s->dec_sum = 0.f;
        }
    }
    s->count = keep;
    return __builtin_sqrtf(power / (float)n);
}

static float fundamental(const State *s) {
    if (s->count < WINDOW + MAX_LAG + 1) return 0.f;
    float corr[MAX_LAG + 2], best = 0.f, e = 0.f;
    const float *a = s->samples + (s->count - WINDOW);
    for (int j = 0; j < WINDOW; ++j) e += a[j]*a[j];
    if (e < WINDOW * 120.f * 120.f) return 0.f;
    for (int lag = MIN_LAG-1; lag <= MAX_LAG+1; ++lag) {
        const float *b = a-lag;
        float cross = 0.f, prev = 0.f;
        for (int j = 0; j < WINDOW; ++j) {
            cross += a[j]*b[j];
            prev += b[j]*b[j];
        }
        corr[lag] = cross / __builtin_sqrtf(e*prev + 1.f);
        if (corr[lag] > best) best = corr[lag];
    }
    /* Prefer the first credible local peak to a subharmonic, with a small
     * continuity bonus for the last measured period. No guessed F0 in gaps. */
    int winner = 0;
    float score = 0.f;
    for (int lag = MIN_LAG; lag <= MAX_LAG; ++lag) {
        float c = corr[lag];
        if (c < .57f || c < .84f*best || c < corr[lag-1] || c < corr[lag+1]) continue;
        float close = unit(1.f - 3.f*absf(s->prev_hz * lag / 4000.f - 1.f));
        float v = c + .065f*close - .0035f*lag;
        if (v > score) { winner = lag; score = v; }
    }
    if (!winner) return 0.f;
    float l = corr[winner-1], m = corr[winner], r = corr[winner+1];
    float frac = .5f*(r-l) / (2.f*m-l-r + .000001f);
    return 4000.f / (winner + clip(frac, -.5f, .5f));
}

static void intonation(State *s, float hz, float dt) {
    Memory *m = &s->memory;
    if (hz > 0.f) {
        if (m->register_hz == 0.f) m->register_hz = hz;
        if (s->pitch == 0.f) s->mid_pitch = s->pitch = m->register_hz;
        /* Limit isolated octave errors before averaging. A phrase contour
         * (~150 ms versus ~500 ms and a longer speaker reference) shapes
         * posture. No per-syllable pitch-to-joint conversion. */
        float f = clip(hz, .65f*s->pitch, 1.42f*s->pitch);
        s->pitch = follow(s->pitch, f, .13f*dt);
        s->mid_pitch = follow(s->mid_pitch, s->pitch, .041f*dt);
        m->register_hz = follow(m->register_hz, s->pitch, .014f*dt);
        float t = (2.35f*(s->pitch-m->register_hz) + 2.0f*(s->pitch-s->mid_pitch))
                  / m->register_hz;
        s->trend = follow(s->trend, bipolar(t), .21f*dt);
        s->prev_hz = hz;
    } else {
        s->trend *= 1.f - (s->rest_ms >= 120.f ? .15f : .022f)*dt;
        if (s->rest_ms >= 160.f) s->prev_hz = 0.f;
    }
}

/* 20 ms per full block. Short final blocks use their true duration. */
API void prosody_push(void *state, const int16_t *pcm, int n, float *out) {
    if (!out) return;
    for (int i = 0; i < 8; ++i) out[i] = 0.f;
    if (!state || !pcm || n <= 0 || n > 320) return;
    State *s = state;
    Memory *m = &s->memory;
    float dt = (float)n / 320.f;
    float rms = collect(s, pcm, n);
    float hz = rms >= 255.f ? fundamental(s) : 0.f;
    int active = rms >= (s->speaking ? 255.f : 455.f);
    int onset = active && !s->speaking;
    float gap = s->rest_ms;
    if (active) {
        s->speaking = 1;
        s->rest_ms = 0.f;
        if (onset) s->phrase += 1.f;
    } else {
        s->rest_ms = clip(gap + 20.f*dt, 0.f, 60000.f);
        if (s->rest_ms >= 160.f) s->speaking = 0;
    }
    intonation(s, hz, dt);
    float tone = s->trend;
    float rise = unit((rms-s->envelope) / (m->level + 500.f));
    float prominence = bipolar((rms-m->level) / (m->level + 400.f));
    float stress = active ? unit(.56f*rise + .64f*prominence + .16f*absf(tone)) : 0.f;
    s->envelope = follow(s->envelope, rms, .32f*dt);
    s->accent = follow(s->accent, stress, (stress > s->accent ? .60f : .19f)*dt);
    if (active) m->level = follow(m->level, clip(rms, 650.f, 5200.f), .036f*dt);

    /* Resume from the previous phase and posture. A longer breath gives
     * more weight to the new onset, whose prominence and register steer
     * the change in focus. No segment index or pre-chosen gesture. */
    if (onset) {
        float breath = unit(gap / 480.f);
        float launch = bipolar(1.4f*prominence + .65f*tone - .38f*m->focus);
        m->focus = follow(m->focus, launch, .48f + .30f*breath);
        m->tilt = follow(m->tilt, bipolar(tone - .8f*launch), .47f);
    }
    float loud = active ? unit(1.89f*(rms-190.f)/(rms+1300.f)) : 0.f;
    s->drive = follow(s->drive, loud, (loud > s->drive ? .57f : .25f)*dt);
    if (s->phrase > 0.f && s->rest_ms < 260.f) {
        float strength = s->accent;
        float fade = unit((260.f-s->rest_ms)/180.f);
        float pace = .81f + .30f*s->drive + .29f*strength + .15f*tone;
        s->speed = follow(s->speed, pace, .19f*dt);
        float tick = .02f*dt*fade*s->speed;
        m->phase[0] += tick*(2.04f + .26f*strength + .12f*tone);
        m->phase[1] += tick*(.56f + .10f*tone + .065f*m->focus);
        m->phase[2] += tick*(1.23f - .15f*tone + .18f*strength);
        for (int i = 0; i < 3; ++i) if (m->phase[i] >= 1.f) m->phase[i] -= 1.f;
        m->focus = follow(m->focus, bipolar(.84f*tone + .44f*prominence), .038f*dt);
        m->tilt = follow(m->tilt, bipolar(.68f*tone - .60f*m->focus), .066f*dt);
        float a = unit(s->drive*(.96f + .20f*strength))*fade;
        float target[3] = {
            6.75f*a*bipolar((.80f+.18f*strength)*wave(m->phase[0]) - .40f*tone),
            11.25f*a*bipolar(.87f*wave(m->phase[1]) + .44f*m->focus),
            3.375f*a*bipolar(.89f*wave(m->phase[2]) + .52f*m->tilt - .13f*tone)
        };
        const float limit[3] = {6.75f,11.25f,3.375f};
        const float slew[3] = {2.2f,1.65f,.9f};
        for (int i = 0; i < 3; ++i) {
            float delta = clip(.59f*(target[i]-s->pos[i]), -slew[i], slew[i]);
            s->pos[i] = clip(s->pos[i] + dt*delta, -limit[i], limit[i]);
            out[i] = s->pos[i];
        }
    } else {
        for (int i = 0; i < 3; ++i) s->pos[i] = 0.f;
        s->accent = s->drive = 0.f;
    }
    out[3] = hz;
    out[4] = rms;
    out[5] = s->accent;
    out[6] = s->rest_ms;
    out[7] = s->phrase;
}
