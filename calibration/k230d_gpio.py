#!/usr/bin/python3 -B
"""K230D Lite GPIO access and SoC temperature conversion."""
import contextlib
import fcntl
import mmap
import os
from pathlib import Path
import struct

MODEL = b"K230D CanMV Lushanpi Lite"
AMP_EN = 10  # Lite onboard HT6872, active high.
TX_ENABLE = 20
ZONE = Path("/sys/class/thermal/thermal_zone0")


# Linux GPIO character device v1 (enabled on the stock Lite kernel).
@contextlib.contextmanager
def output(pin):
    chip, offset = divmod(pin, 32)
    controller = {AMP_EN: "9140b000.gpio", TX_ENABLE: "9140b000.gpio"}[pin]
    if controller not in Path(f"/sys/bus/gpio/devices/gpiochip{chip}").resolve().parts:
        raise RuntimeError("Unexpected GPIO controller")
    request = bytearray(struct.pack("=I252xI64x32sIi", offset, 2, b"easyduck", 1, -1))
    with open(f"/dev/gpiochip{chip}", "rb", buffering=0) as dev:
        fcntl.ioctl(dev, 0xc16cb403, request)
    fd = struct.unpack_from("=i", request, len(request)-4)[0]
    try:
        yield fd
    finally:
        try:
            fcntl.ioctl(fd, 0xc040b409, bytes(64))
            fcntl.ioctl(fd, 0xc054b40a, struct.pack("=I80x", 1))  # Back to input
        finally:
            os.close(fd)


@contextlib.contextmanager
def pads(write=False):
    with open("/dev/mem", "r+b" if write else "rb", buffering=0) as mem:
        access = mmap.ACCESS_WRITE if write else mmap.ACCESS_READ
        with mmap.mmap(mem.fileno(), 4096, access=access, offset=0x91105000) as page:
            yield page


def mux(page, pin):
    return struct.unpack_from("<I", page, pin*4)[0]


def temperature(raw):
    # K230 Linux driver API, TS. This driver returns a ready bit and a 12-bit code.
    c = raw & 0xfff
    if raw >> 12 != 1 or not 2800 <= c <= 3400:
        raise ValueError("Invalid K230 temperature code")
    return (((1.01472e-10*c - 1.10063e-6)*c + 4.36150e-3)*c - 7.10128)*c + 3565.87
