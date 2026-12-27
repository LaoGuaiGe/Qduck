// SPDX-License-Identifier: Apache-2.0
// Keep the last stop bit and the GPIO transition in one native call.
// Build with the board compiler: $CC -O2 -fPIC -shared k230d_uart.c -o k230d_uart.so
#define _GNU_SOURCE
#include <errno.h>
#include <linux/gpio.h>
#include <linux/serial.h>
#include <stdint.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

static int set_de(int line, int tx)
{
    struct gpiohandle_data data = { .values = { tx } };
    int rc;
    do {
        rc = ioctl(line, GPIOHANDLE_SET_LINE_VALUES_IOCTL, &data);
    } while (rc < 0 && errno == EINTR);
    return rc;
}

static int64_t time_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000 + ts.tv_nsec;
}

// Allow only the two read operations on the known EasyDuck joints.
static int read_only(const uint8_t *q, size_t size)
{
    static const uint8_t ids[15] = {20,21,22,23,24,30,31,32,33,34,10,11,12,13,14};
    if (!q || (size != 8 && size != 23) || q[0] != 255 || q[1] != 255 ||
        q[3] != size-4 || !((q[5] == 40 && q[6] == 1) || (q[5] == 56 && q[6] == 15)))
        return 0;
    uint8_t sum = 0;
    for (size_t i = 2; i < size; ++i)
        sum += q[i];
    if (sum != 255)
        return 0;
    if (size == 8)
        return q[4] == 2 && q[2] >= 10 && q[2] <= 34 && q[2]%10 <= 4;
    if (q[2] != 254 || q[4] != 0x82)
        return 0;
    for (size_t i = 0; i < sizeof(ids); ++i)
        if (q[7+i] != ids[i])
            return 0;
    return 1;
}

static int transmit(int tty, int line, const uint8_t *q, size_t size)
{
    int error = 0;
    if (set_de(line, 1) < 0)
        return -errno;
    ssize_t written = write(tty, q, size);
    // Match the Rust transport: bound the drain, not scheduling before write().
    int64_t deadline = time_ns() + 2000000;
    if (written != (ssize_t)size)
        error = written < 0 ? errno : EIO;
    while (written > 0) {
        int lsr;
        if (ioctl(tty, TIOCSERGETLSR, &lsr) < 0) {
            error = errno;
            break;
        }
        if (lsr & TIOCSER_TEMT)
            break;
        if (time_ns() >= deadline) {
            error = ETIMEDOUT;
            break;
        }
    }
    if (set_de(line, 0) < 0)
        return -errno;
    return -error;
}

int k230d_query(int tty, int line, const uint8_t *q, size_t size)
{
    return read_only(q, size) ? transmit(tty, line, q, size) : -EINVAL;
}

// Calibration never needs a broadcast, an ID change or an EEPROM write.
// Only allow the volatile turn reset and the fields used by hardware.Bus.
static int calibration_packet(const uint8_t *q, size_t n)
{
    if (!q || n < 6 || n > 9 || q[0] != 255 || q[1] != 255 ||
        q[2] < 10 || q[2] > 34 || q[2]%10 > 4 || q[3] != n-4)
        return 0;
    uint8_t sum = 0;
    for (size_t i=2; i<n; ++i)
        sum += q[i];
    if (sum != 255)
        return 0;
    if (q[4] == 0x0a)
        return n == 6;
    if (q[4] == 2 && n == 8)
        return (q[5] == 33 && q[6] == 1) || (q[5] == 9 && q[6] == 4) ||
               ((q[5] == 28 || q[5] == 42 || q[5] == 44 ||
                 q[5] == 46 || q[5] == 50) && q[6] == 2);
    if (q[4] != 3)
        return 0;
    if (n == 8)
        return q[5] == 40 && q[6] <= 1;
    return n == 9 && ((q[5] == 42 && q[7] < 16) || q[5] == 44 ||
                       q[5] == 46 || (q[5] == 50 && q[6] == 10 && q[7] == 20));
}

int k230d_calibrate(int tty, int line, const uint8_t *q, size_t size)
{
    return calibration_packet(q, size) ? transmit(tty, line, q, size) : -EINVAL;
}
