/* K230 Linux v1.5, GC2093 on CSI2 -> ISP NV12 -> Canaan MVX H.264.
 * One process per video session. fd 0 is a private SOCK_SEQPACKET socket.
 * Output is a little-endian monotonic capture time (ns), then Annex B bytes.
 * The parent terminates this helper on backpressure. No frame is saved. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

enum { WIDTH = 640, HEIGHT = 360, FPS = 10, MAX_BUFS = 6, MAX_PLANES = 2 };
struct plane { uint8_t *ptr; size_t len; unsigned stride; };
struct queue {
    int fd;
    enum v4l2_buf_type type;
    unsigned count, planes;
    struct plane buf[MAX_BUFS][MAX_PLANES];
    unsigned used[MAX_PLANES];
};
struct frame { struct v4l2_buffer b; struct v4l2_plane planes[MAX_PLANES]; };

static uint64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static int call(int fd, unsigned long op, void *arg)
{
    int rc;
    do rc = ioctl(fd, op, arg); while (rc < 0 && errno == EINTR);
    return rc;
}

static int device(const char *path, unsigned cap)
{
    int fd = open(path, O_RDWR | O_CLOEXEC | O_NONBLOCK);
    struct v4l2_capability c = {0};
    if (fd < 0 || call(fd, VIDIOC_QUERYCAP, &c) < 0) exit(10);
    unsigned flags = c.capabilities & V4L2_CAP_DEVICE_CAPS ? c.device_caps : c.capabilities;
    if (!(flags & cap) || !(flags & V4L2_CAP_STREAMING)) exit(11);
    return fd;
}

static void format(struct queue *q, unsigned pixel)
{
    struct v4l2_format fmt = {.type = q->type};
    unsigned stride[MAX_PLANES] = {0};
    if (V4L2_TYPE_IS_MULTIPLANAR(q->type)) {
        struct v4l2_pix_format_mplane *p = &fmt.fmt.pix_mp;
        p->width = WIDTH;
        p->height = HEIGHT;
        p->field = V4L2_FIELD_NONE;
        p->pixelformat = pixel;
        p->num_planes = pixel == V4L2_PIX_FMT_H264 ? 1 : 2;
        if (call(q->fd, VIDIOC_S_FMT, &fmt) || p->pixelformat != pixel ||
            p->width != WIDTH || p->height != HEIGHT || !p->num_planes ||
            p->num_planes > MAX_PLANES) exit(12);
        q->planes = p->num_planes;
        for (unsigned j=0; j<q->planes; ++j) {
            stride[j] = p->plane_fmt[j].bytesperline;
            q->used[j] = p->plane_fmt[j].sizeimage;
        }
    } else {
        struct v4l2_pix_format *p = &fmt.fmt.pix;
        p->width = WIDTH;
        p->height = HEIGHT;
        p->field = V4L2_FIELD_NONE;
        p->pixelformat = pixel;
        if (call(q->fd, VIDIOC_S_FMT, &fmt) || p->pixelformat != pixel ||
            p->width != WIDTH || p->height != HEIGHT) exit(13);
        q->planes = 1;
        stride[0] = p->bytesperline;
    }
    for (unsigned i=0; i<MAX_BUFS; ++i)
        for (unsigned j=0; j<q->planes; ++j)
            q->buf[i][j].stride = stride[j] ? stride[j] : WIDTH;
}

static void init_frame(struct queue *q, struct frame *f, unsigned i)
{
    memset(f, 0, sizeof(*f));
    f->b.type = q->type;
    f->b.memory = V4L2_MEMORY_MMAP;
    f->b.index = i;
    if (V4L2_TYPE_IS_MULTIPLANAR(q->type)) {
        f->b.m.planes = f->planes;
        f->b.length = q->planes;
    }
}

static void put(struct queue *q, unsigned i, uint64_t ns)
{
    struct frame f;
    init_frame(q, &f, i);
    if (V4L2_TYPE_IS_MULTIPLANAR(q->type)) {
        for (unsigned j=0; j<q->planes; ++j) {
            f.planes[j].length = q->buf[i][j].len;
            if (V4L2_TYPE_IS_OUTPUT(q->type)) f.planes[j].bytesused = q->used[j];
        }
    }
    f.b.timestamp.tv_sec = ns / 1000000000;
    f.b.timestamp.tv_usec = ns / 1000 % 1000000;
    if (call(q->fd, VIDIOC_QBUF, &f.b)) exit(14);
}

static int take(struct queue *q, struct frame *f)
{
    init_frame(q, f, 0);
    if (call(q->fd, VIDIOC_DQBUF, &f->b)) {
        if (errno == EAGAIN) return -1;
        exit(15);
    }
    if (f->b.index >= q->count || (f->b.flags & V4L2_BUF_FLAG_ERROR)) exit(16);
    return (int)f->b.index;
}

static void allocate(struct queue *q, unsigned count)
{
    struct v4l2_requestbuffers r = {.type=q->type, .memory=V4L2_MEMORY_MMAP, .count=count};
    if (call(q->fd, VIDIOC_REQBUFS, &r) || !r.count || r.count > MAX_BUFS) exit(17);
    q->count = r.count;
    for (unsigned i=0; i<r.count; ++i) {
        struct frame f;
        init_frame(q,&f,i);
        if (call(q->fd, VIDIOC_QUERYBUF, &f.b)) exit(18);
        for (unsigned j=0; j<q->planes; ++j) {
            struct plane *p = &q->buf[i][j];
            int multi = V4L2_TYPE_IS_MULTIPLANAR(q->type);
            size_t offset = multi ? f.planes[j].m.mem_offset : f.b.m.offset;
            p->len = multi ? f.planes[j].length : f.b.length;
            if (!p->len || p->len > 2*1024*1024 || p->len < q->used[j]) exit(19);
            p->ptr = mmap(NULL,p->len,PROT_READ|PROT_WRITE,MAP_SHARED,q->fd,offset);
            if (p->ptr == MAP_FAILED) exit(20);
        }
        if (!V4L2_TYPE_IS_OUTPUT(q->type)) put(q,i,0);
    }
}

static void control(int fd, unsigned id, int value)
{
    struct v4l2_control c = {.id=id, .value=value};
    if (call(fd, VIDIOC_S_CTRL, &c)) exit(21);
}

/* Rotate the inverted camera during the existing ISP -> MVX copy. NV12
 * chroma samples are UV pairs, so reverse their order without swapping U/V. */
static inline void reverse_row(uint8_t *dst, const uint8_t *src, int chroma)
{
    _Static_assert(WIDTH % 8 == 0, "NV12 row must contain whole 64-bit blocks");
    if ((((uintptr_t)dst | (uintptr_t)src) & 7) == 0) {
        dst = __builtin_assume_aligned(dst, 8);
        src = __builtin_assume_aligned(src, 8);
        for (unsigned x=0; x<WIDTH; x+=8) {
            uint64_t v;
            memcpy(&v, src + WIDTH - x - 8, sizeof v);
            v = (v << 32) | (v >> 32);
            v = ((v & UINT64_C(0x0000ffff0000ffff)) << 16) |
                ((v & UINT64_C(0xffff0000ffff0000)) >> 16);
            if (!chroma)
                v = ((v & UINT64_C(0x00ff00ff00ff00ff)) << 8) |
                    ((v & UINT64_C(0xff00ff00ff00ff00)) >> 8);
            memcpy(dst + x, &v, sizeof v);
        }
    } else {
        unsigned step = chroma ? 2 : 1;
        for (unsigned x=0; x<WIDTH; x+=step)
            memcpy(dst + x, src + WIDTH - x - step, step);
    }
}

static void copy_frame(struct plane src, struct queue *q, unsigned i)
{
    if (src.stride < WIDTH || src.stride > src.len/(HEIGHT*3/2)) exit(22);
    for (int j=0;j<2;++j) {
        struct plane dst = q->buf[i][q->planes == 1 ? 0 : j];
        unsigned lines = j ? HEIGHT/2 : HEIGHT;
        size_t off = j && q->planes == 1 ? (size_t)dst.stride*HEIGHT : 0;
        if (dst.stride < WIDTH || off >= dst.len || dst.stride > (dst.len-off)/lines) exit(22);
        for (unsigned row=0; row<lines; ++row) {
            reverse_row(dst.ptr + off + (lines-1-row)*dst.stride, src.ptr, j);
            src.ptr += src.stride;
        }
    }
}

/* Do not spend CPU on rotation or feed another frame to the encoder while
 * the peer has not consumed its last packet. Keep draining the ISP. */
static int can_encode(void)
{
#ifdef TIOCOUTQ
    int queued;
    if (call(0, TIOCOUTQ, &queued) == 0) return queued == 0;
#endif
    struct pollfd p = {0, POLLOUT, 0};
    int rc;
    do rc = poll(&p, 1, 0); while (rc < 0 && errno == EINTR);
    if (rc < 0 || (p.revents & (POLLHUP | POLLERR | POLLNVAL))) exit(25);
    return (p.revents & POLLOUT) != 0;
}

/* SEQPACKET sends a whole access unit or nothing. On backpressure keep
 * ownership of this MVX slot and its timestamp rather than dropping an
 * encoded reference picture or allocating a second copy. */
static int send_packet(struct plane plane, struct v4l2_plane b, uint64_t ns)
{
    struct iovec io[] = {{&ns,8},{plane.ptr+b.data_offset,b.bytesused-b.data_offset}};
    struct msghdr m = {.msg_iov=io,.msg_iovlen=2};
    if (!io[1].iov_len) return 1;
    ssize_t n;
    do n = sendmsg(0,&m,MSG_DONTWAIT | MSG_NOSIGNAL); while (n < 0 && errno == EINTR);
    if (n < 0) {
        if (errno == EAGAIN || errno == EWOULDBLOCK) return 0;
        if (errno == EPIPE || errno == ECONNRESET || errno == ENOTCONN) exit(25);
        if (errno == EMSGSIZE) exit(30);
        if (errno == ENOMEM || errno == ENOBUFS) exit(31);
        exit(32);
    }
    if ((size_t)n != sizeof ns + io[1].iov_len) exit(33);
    return 1;
}

/* Standalone preview never opens the VPU. No JPEG dependencies are
 * resolved in the original no-argument AI path. */
#include <stdio.h>
#include <dlfcn.h>
#include <jpeglib.h>

enum { SMALL_W = WIDTH/2, SMALL_H = HEIGHT/2, PREVIEW_FPS = 15, QUALITY = 55 };
struct jpeg_strip {
    JSAMPLE y[16][SMALL_W], u[8][SMALL_W/2], v[8][SMALL_W/2];
    JSAMPROW yp[16], up[8], vp[8];
};

/* Downsample and rotate in one pass. Each source chroma pair describes
 * a 2x2 luma cell. Pad the last iMCU by repeating the last visible row. */
static void strip(struct jpeg_strip *s, struct plane src, unsigned first)
{
    for (unsigned y=0; y<16; y++) {
        unsigned row=first+y<SMALL_H?first+y:SMALL_H-1;
        const uint8_t *a=src.ptr+(HEIGHT-2-2*row)*src.stride;
        const uint8_t *b=a+src.stride;
        uint8_t *out=s->yp[y]=s->y[y];
        for (unsigned x=0; x<SMALL_W; x++) {
            unsigned i=WIDTH-2-2*x;
            out[x]=(a[i]+a[i+1]+b[i]+b[i+1]+2)/4;
        }
    }
    for (unsigned y=0; y<8; y++) {
        unsigned row=first/2+y<SMALL_H/2?first/2+y:SMALL_H/2-1;
        const uint8_t *a=src.ptr+(HEIGHT+HEIGHT/2-2-2*row)*src.stride;
        const uint8_t *b=a+src.stride;
        uint8_t *u=s->up[y]=s->u[y], *v=s->vp[y]=s->v[y];
        for (unsigned x=0; x<SMALL_W/2; x++) {
            unsigned i=WIDTH-4-4*x;
            u[x]=(a[i]+a[i+2]+b[i]+b[i+2]+2)/4;
            v[x]=(a[i+1]+a[i+3]+b[i+1]+b[i+3]+2)/4;
        }
    }
}

static int exposed(struct plane src)
{
    unsigned sum=0, n=0;
    for (unsigned y=8; y<HEIGHT; y+=16)
        for (unsigned x=8; x<WIDTH; x+=16) {
            sum+=src.ptr[y*src.stride+x];
            n++;
        }
    return sum>=40*n;
}

/* Only touched JPEG pages consume physical memory. */
static JOCTET compressed[128*1024];
static void begin_jpeg(j_compress_ptr c)
{
    c->dest->next_output_byte=compressed;
    c->dest->free_in_buffer=sizeof compressed;
}
static boolean jpeg_full(j_compress_ptr c) { (void)c; exit(34); }
static void end_jpeg(j_compress_ptr c) { (void)c; }

static int preview_jpeg(void)
{
    void *lib=dlopen("libjpeg.so.9",RTLD_NOW|RTLD_LOCAL);
    if (!lib) return 35;
#define JPEG_FN(name) __typeof__(&name) p_##name=(__typeof__(&name))dlsym(lib,#name); if (!p_##name) return 36
    JPEG_FN(jpeg_std_error);
    JPEG_FN(jpeg_CreateCompress);
    JPEG_FN(jpeg_set_defaults);
    JPEG_FN(jpeg_set_quality);
    JPEG_FN(jpeg_start_compress);
    JPEG_FN(jpeg_write_raw_data);
    JPEG_FN(jpeg_finish_compress);
#undef JPEG_FN
    struct jpeg_error_mgr err;
    struct jpeg_compress_struct c={0};
    struct jpeg_destination_mgr dest={.init_destination=begin_jpeg,
        .empty_output_buffer=jpeg_full,.term_destination=end_jpeg};
    c.err=p_jpeg_std_error(&err);
    p_jpeg_CreateCompress(&c,JPEG_LIB_VERSION,sizeof c);
    c.dest=&dest;
    c.image_width=SMALL_W;
    c.image_height=SMALL_H;
    c.input_components=3;
    c.in_color_space=JCS_YCbCr;
    p_jpeg_set_defaults(&c);
    p_jpeg_set_quality(&c,QUALITY,TRUE);
    c.raw_data_in=TRUE;
    c.dct_method=JDCT_IFAST;
    for (int i=0; i<3; i++)
        c.comp_info[i].h_samp_factor=c.comp_info[i].v_samp_factor=i?1:2;
    struct jpeg_strip s;
    JSAMPARRAY rows[]={s.yp,s.up,s.vp};
    int cam=device("/dev/video1",V4L2_CAP_VIDEO_CAPTURE);
    struct queue sensor={.fd=cam,.type=V4L2_BUF_TYPE_VIDEO_CAPTURE};
    format(&sensor,V4L2_PIX_FMT_NV12);
    allocate(&sensor,3);
    if (call(cam,VIDIOC_STREAMON,&sensor.type)) return 24;
    uint64_t first=0,next=0;
    for (;;) {
        struct pollfd p[]={{cam,POLLIN,0},{0,POLLIN,0}};
        int rc=poll(p,2,1200);
        if (rc<0 && errno==EINTR) continue;
        if (rc<=0 || p[1].revents) return 25;
        if (p[0].revents & (POLLERR|POLLHUP|POLLNVAL)) return 28;
        struct frame f;
        int i;
        if (!(p[0].revents & POLLIN) || (i=take(&sensor,&f))<0) continue;
        struct plane src=sensor.buf[i][0];
        if (src.stride<WIDTH || src.stride>src.len/(HEIGHT*3/2)) return 22;
        uint64_t ns=now_ns();
        if (!first) first=ns;
        if (ns<next || (!next && ns-first<700000000 &&
            (ns-first<400000000 || !exposed(src))) || !can_encode()) {
            put(&sensor,i,0);
            continue;
        }
        p_jpeg_start_compress(&c,TRUE);
        for (unsigned row=0; row<SMALL_H; row+=16) {
            strip(&s,src,row);
            if (p_jpeg_write_raw_data(&c,rows,16)!=16) return 37;
        }
        put(&sensor,i,0);
        p_jpeg_finish_compress(&c);
        struct plane out={.ptr=compressed};
        struct v4l2_plane packet={.bytesused=sizeof compressed-dest.free_in_buffer};
        /* Every JPEG is independent. A congested receiver can skip it. */
        send_packet(out,packet,ns);
        const uint64_t period=1000000000/PREVIEW_FPS;
        next=(next && ns-next<period?next:ns)+period;
    }
}

int main(int argc, char **argv)
{
    /* Yield first to motion, web traffic and audio when the Linux core is busy. */
    if (nice(8) == -1 && errno) return 9;
    if (argc==2 && strcmp(argv[1],"--preview-jpeg")==0) return preview_jpeg();
    if (argc!=1) return 38;
    int cam = device("/dev/video1",V4L2_CAP_VIDEO_CAPTURE);
    int vpu = device("/dev/video0",V4L2_CAP_VIDEO_M2M_MPLANE);
    struct queue sensor = {.fd=cam, .type=V4L2_BUF_TYPE_VIDEO_CAPTURE};
    struct queue raw = {.fd=vpu, .type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE};
    struct queue coded = {.fd=vpu, .type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE};
    format(&sensor,V4L2_PIX_FMT_NV12);
    format(&raw,V4L2_PIX_FMT_NV12);
    format(&coded,V4L2_PIX_FMT_H264);
    if (coded.planes != 1) return 23;
    /* SDK mvx-v4l2-controls.h: frame rate in Q16, start codes by default. */
    control(vpu,V4L2_CTRL_CLASS_CODEC+0x2000,FPS<<16);
    control(vpu,V4L2_CID_MPEG_VIDEO_B_FRAMES,0);
    control(vpu,V4L2_CID_MPEG_VIDEO_GOP_SIZE,2*FPS);
    control(vpu,V4L2_CID_MPEG_VIDEO_BITRATE,400000);
    control(vpu,V4L2_CID_MPEG_VIDEO_FRAME_RC_ENABLE,1);
    allocate(&sensor,3);
    allocate(&raw,2);
    allocate(&coded,2);
    if (call(cam,VIDIOC_STREAMON,&sensor.type) ||
        call(vpu,VIDIOC_STREAMON,&coded.type) ||
        call(vpu,VIDIOC_STREAMON,&raw.type)) return 24;
    unsigned busy = 0;
    uint64_t next = 0, last = 0;
    int held = -1;
    struct v4l2_plane pending = {0};
    uint64_t pending_ns = 0, expires = 0;
    for (;;) {
        struct pollfd p[] = {{cam,POLLIN,0}, {vpu,(held < 0 ? POLLIN : 0) | (busy ? POLLOUT : 0),0},
                             {0,POLLIN,0}};
        int rc = poll(p,3,held < 0 ? 1200 : 40);
        if (rc < 0 && errno == EINTR) continue;
        if (rc < 0 || (!rc && held < 0) || p[2].revents) return 25;
        struct frame f;
        int i;
        if (busy && (p[1].revents & POLLOUT))
            while ((i=take(&raw,&f)) >= 0) busy &= ~(1u << i);
        /* Retry on frame cadence or a 40 ms idle tick, never busy-poll a
         * socket that reports writable but cannot fit the full packet. */
        if (held >= 0) {
            if (now_ns() >= expires) return 27;
            if (send_packet(coded.buf[held][0], pending, pending_ns)) {
                put(&coded,held,0);
                held = -1;
            }
        } else if (p[1].revents & POLLIN) {
            while ((i=take(&coded,&f)) >= 0) {
                struct v4l2_plane b = f.planes[0];
                if (b.bytesused > coded.buf[i][0].len || b.data_offset > b.bytesused) return 26;
                uint64_t ns = (uint64_t)f.b.timestamp.tv_sec*1000000000 + f.b.timestamp.tv_usec*1000;
                if (!ns || ns > last || last-ns > 1000000000) ns = last;
                if (!send_packet(coded.buf[i][0], b, ns)) {
                    held = i;
                    pending = b;
                    pending_ns = ns;
                    expires = now_ns() + 2000000000ULL;
                    break;
                }
                put(&coded,i,0);
            }
        }
        if ((p[0].revents & POLLIN) && (i=take(&sensor,&f)) >= 0) {
            uint64_t ns = now_ns();
            if (ns >= next && held < 0 && busy != (1u<<raw.count)-1 && can_encode()) {
                unsigned slot = __builtin_ctz(~busy);
                copy_frame(sensor.buf[i][0],&raw,slot);
                put(&raw,slot,ns);
                busy |= 1u << slot;
                last = ns;
                /* At ~33 ms per input, waiting 100 ms after each actual frame
                 * skips the third frame every time. Retain the target phase. */
                const uint64_t period = 1000000000/FPS;
                next = (next && ns-next < period ? next : ns) + period;
            }
            put(&sensor,i,0);
        }
        if (p[0].revents & (POLLERR|POLLHUP|POLLNVAL)) return 28;
        if (p[1].revents & (POLLERR|POLLHUP|POLLNVAL)) return 29;
    }
}
