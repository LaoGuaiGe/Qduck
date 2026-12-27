// SPDX-License-Identifier: Apache-2.0
// $CC -O2 -fPIC -fvisibility=hidden -shared k230d_id.c -o libk230d_id.so
// Share the bounded tty turnaround with the normal UART helper. This separate
// library has no effect on the read-only monitor or regular calibration API.
#include "k230d_uart.c"

static int id_packet(const uint8_t *q, size_t n)
{
    if (!q || (n != 6 && n != 8 && n != 9) ||
        q[0] != 255 || q[1] != 255 || q[2] > 253 || q[3] != n - 4)
        return 0;
    uint8_t sum = 0;
    for (size_t i = 2; i < n; ++i)
        sum += q[i];
    if (sum != 255)
        return 0;

    if (n == 6)
        return q[4] == 0x0a;  // volatile turn reset for an explicitly requested hold
    if (q[4] == 2 && n == 8) {
        switch (q[5]) {
        case 5: case 33: case 40: case 55:
            return q[6] == 1;
        case 9:
            return q[6] == 4;
        case 28: case 42: case 44: case 46: case 50: case 56:
            return q[6] == 2;
        }
    }
    if (q[4] != 3)
        return 0;
    if (n == 8)
        return (q[5] == 5 && q[6] <= 253 && q[6] != q[2]) ||
               ((q[5] == 55 || q[5] == 40) && q[6] <= 1);
    // Only the same volatile fields as a normal hold-current-position command.
    return n == 9 && ((q[5] == 42 && q[7] < 16) ||
                     (q[5] == 44 && q[7] < 8 && (q[6] || q[7])) ||
                     q[5] == 46 || (q[5] == 50 && q[6] == 10 && q[7] == 20));
}

__attribute__((visibility("default")))
int k230d_id(int tty, int line, int kernel, const uint8_t *q, size_t n)
{
    if (!id_packet(q, n))
        return -EINVAL;
    // The driver handles unicast reads on the 15 assigned joint IDs. Its
    // direction ioctl is also used with ttyS1 for e.g. the turn reset command.
    if (kernel && q[4] == 2 && q[2] >= 10 && q[2] <= 34 && q[2] % 10 <= 4) {
        ssize_t written = write(line, q, n);
        return written == (ssize_t)n ? 0 : -(written < 0 ? errno : EIO);
    }
    return transmit(tty, line, q, n);
}
