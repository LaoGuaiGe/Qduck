/* One M2 UVC capture. Keep the existing timestamped JPEG/H.264 socket protocol. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

enum { JPEG_MAX = 128 * 1024, H264_MAX = 160 * 1024 - 8 };
static volatile sig_atomic_t stopping;

struct stream {
    size_t used, next;
    bool started;
    unsigned char data[2 * H264_MAX];
};

static void stop(int signal_number)
{
    (void)signal_number;
    stopping = 1;
}

static bool capture_device(const char *path, bool require_uvc)
{
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    struct v4l2_capability cap = {0};
    if (fd < 0) return false;
    int rc = ioctl(fd, VIDIOC_QUERYCAP, &cap);
    close(fd);
    if (rc < 0 || (require_uvc && strncmp((const char *)cap.driver, "uvcvideo", sizeof(cap.driver))))
        return false;
    unsigned features = cap.capabilities & V4L2_CAP_DEVICE_CAPS ? cap.device_caps : cap.capabilities;
    return (features & V4L2_CAP_VIDEO_CAPTURE) && (features & V4L2_CAP_STREAMING);
}

static const char *camera(char path[32])
{
    const char *configured = getenv("EASYDUCK_M2_CAMERA");
    if (configured && *configured)
        return capture_device(configured, false) ? configured : NULL;
    for (unsigned n = 0; n < 64; ++n) {
        snprintf(path, 32, "/dev/video%u", n);
        if (capture_device(path, true)) return path;
    }
    return NULL;
}

static int send_frame(const unsigned char *frame, size_t size, size_t limit)
{
    if (!size || size > limit) return 0;
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) < 0) return -1;
    uint64_t stamp = (uint64_t)now.tv_sec * 1000000000ULL + now.tv_nsec;
    struct iovec parts[] = {{&stamp, sizeof(stamp)}, {(void *)frame, size}};
    struct msghdr packet = {.msg_iov = parts, .msg_iovlen = 2};
    ssize_t written = sendmsg(STDIN_FILENO, &packet, MSG_DONTWAIT | MSG_NOSIGNAL);
    if (written < 0 && (errno == EAGAIN || errno == EWOULDBLOCK || errno == ENOBUFS))
        return 0; /* The preview must never stall capture. */
    return written == (ssize_t)(sizeof(stamp) + size) ? 0 : -1;
}

static void discard(struct stream *stream, size_t count)
{
    stream->used -= count;
    memmove(stream->data, stream->data + count, stream->used);
    stream->next = 0;
}

static int jpeg_frames(struct stream *stream)
{
    while (stream->next + 1 < stream->used) {
        size_t at = stream->next++;
        unsigned char marker = stream->data[at + 1];
        if (stream->data[at] != 0xff) continue;
        if (marker == 0xd8) {
            discard(stream, at);
            stream->started = true;
            stream->next = 2;
        } else if (marker == 0xd9 && stream->started) {
            /* FFmpeg re-encodes JPEG without embedded EXIF thumbnails. */
            if (send_frame(stream->data, at + 2, JPEG_MAX) < 0) return -1;
            discard(stream, at + 2);
            stream->started = false;
        }
    }
    if (!stream->started && stream->used > 1) discard(stream, stream->used - 1);
    return 0;
}

static int h264_frames(struct stream *stream)
{
    while (stream->next + 4 < stream->used) {
        size_t at = stream->next++;
        const unsigned char *start = stream->data + at;
        if (start[0] || start[1]) continue;
        unsigned code_size = start[2] == 1 ? 3 : (start[2] == 0 && start[3] == 1 ? 4 : 0);
        if (!code_size || (start[code_size] & 31) != 9) continue;
        /* FFmpeg's x264 emits an access-unit delimiter before every frame. */
        if (stream->started) {
            if (send_frame(stream->data, at, H264_MAX) < 0) return -1;
            discard(stream, at);
            at = 0;
        }
        stream->started = true;
        stream->next = at + code_size + 1;
    }
    return 0;
}

static void encode(const char *path, bool jpeg, int output, pid_t parent)
{
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0 || getppid() != parent) _exit(10);
    close(STDIN_FILENO);
    if (open("/dev/null", O_RDONLY) != STDIN_FILENO) _exit(10);
    if (dup2(output, STDOUT_FILENO) < 0) _exit(10);
    close(output);
#define INPUT "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", \
    "-f", "v4l2", "-framerate", "10", "-video_size", "640x480", "-i", path, \
    "-an", "-map_metadata", "-1", "-filter_threads", "1", "-threads", "2"
    if (jpeg)
        execl("/usr/bin/ffmpeg", INPUT, "-c:v", "mjpeg", "-q:v", "7", "-f", "image2pipe", "pipe:1", (char *)NULL);
    else
        execl("/usr/bin/ffmpeg", INPUT, "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
              "-pix_fmt", "yuv420p", "-profile:v", "baseline", "-g", "10", "-b:v", "400k",
              "-maxrate", "400k", "-bufsize", "400k", "-x264-params", "aud=1:repeat-headers=1:scenecut=0",
              "-f", "h264", "pipe:1", (char *)NULL);
#undef INPUT
    _exit(10);
}

static int forward(int input, bool jpeg)
{
    struct pollfd descriptors[] = {{input, POLLIN, 0}, {STDIN_FILENO, POLLRDHUP, 0}};
    struct stream stream = {0};
    while (!stopping) {
        int ready = poll(descriptors, 2, 1000);
        if (ready < 0) {
            if (errno == EINTR) continue;
            return 6;
        }
        if (descriptors[1].revents & (POLLHUP | POLLRDHUP | POLLERR)) return 0;
        if (!(descriptors[0].revents & (POLLIN | POLLHUP | POLLERR))) continue;
        if (stream.used == sizeof(stream.data)) {
            discard(&stream, stream.used - 4);
            stream.started = false;
        }
        ssize_t size = read(input, stream.data + stream.used, sizeof(stream.data) - stream.used);
        if (size < 0 && errno == EINTR) continue;
        if (size <= 0) return 5;
        stream.used += size;
        if ((jpeg ? jpeg_frames(&stream) : h264_frames(&stream)) < 0) return 6;
    }
    return 0;
}

int main(int argc, char **argv)
{
    bool jpeg = argc == 2 && !strcmp(argv[1], "--preview-jpeg");
    bool probe = argc == 2 && !strcmp(argv[1], "--probe");
    if (argc != 1 && !jpeg && !probe) return 2;
    char path[32];
    const char *device = camera(path);
    if (!device) return 3;
    if (probe) return 0;
    if (access("/usr/bin/ffmpeg", X_OK) < 0) return 4;

    struct sigaction action = {.sa_handler = stop};
    sigemptyset(&action.sa_mask);
    if (sigaction(SIGTERM, &action, NULL) < 0 || sigaction(SIGINT, &action, NULL) < 0) return 4;
    int channel[2];
    if (pipe2(channel, O_CLOEXEC) < 0) return 4;
    pid_t parent = getpid(), child = fork();
    if (child < 0) return 4;
    if (child == 0) {
        close(channel[0]);
        encode(device, jpeg, channel[1], parent);
    }
    close(channel[1]);
    int rc = forward(channel[0], jpeg);
    close(channel[0]);
    kill(child, SIGTERM);
    while (waitpid(child, NULL, 0) < 0 && errno == EINTR) {}
    return rc;
}
