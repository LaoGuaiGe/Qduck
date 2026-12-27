// SPDX-License-Identifier: GPL-2.0-only
// K230D Lite, UART1, active-high half-duplex driver on GPIO20.
// The normal 8250 driver owns RX, tty setup and ordinary servo writes.
// Only short reads and selected calibration writes use bounded turnaround.
#include <linux/gpio/consumer.h>
#include <linux/gpio/driver.h>
#include <linux/gpio/machine.h>
#include <uapi/linux/gpio.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/serial_8250.h>
#include <linux/serial_reg.h>
#include <linux/tty.h>
#include <linux/uaccess.h>

// Exported by the 6.6.36 SDK, declared in drivers/tty/serial/8250/8250.h.
extern struct uart_8250_port *serial8250_get_port(int line);

#define ED_UART 1
#define ED_DE 20
#define ED_MAX 23
#define ED_TURN_US 360

static DEFINE_MUTEX(bus_lock);
static struct gpio_desc *de;
static int calib_v1 = 1;
static const struct kernel_param_ops calib_ops = {
	.get = param_get_int,
};
module_param_cb(calib_v1, &calib_ops, &calib_v1, 0444);

static int ed_gpio_match(struct gpio_chip *gc, void *data)
{
	return gc->parent && !strcmp(dev_name(gc->parent), "9140b000.gpio") &&
		gc->ngpio > ED_DE && !gc->can_sleep;
}

static struct uart_port *ed_port(void)
{
	struct uart_8250_port *up = serial8250_get_port(ED_UART);

	if (!up || up->port.mapbase != 0x91401000 ||
	    up->port.line != ED_UART || !up->port.state ||
	    !up->port.membase || !up->port.serial_in ||
	    !up->port.serial_out || up->port.fifosize < 16)
		return NULL;
	return &up->port;
}

static bool ed_read(const u8 *b, size_t n)
{
	static const u8 ids[] = {20,21,22,23,24,30,31,32,33,34,10,11,12,13,14};
	u8 sum = 0;
	int i;

	if ((n != 8 && n != ED_MAX) || b[0] != 255 || b[1] != 255 ||
	    b[3] != n - 4)
		return false;
	for (i = 2; i < n; i++)
		sum += b[i];
	if (sum != 255)
		return false;
	if (n == 8)
		return b[4] == 2 && memchr(ids, b[2], sizeof(ids)) &&
		       b[6] && b[6] <= 15;
	return b[2] == 254 && b[4] == 0x82 &&
	       ((b[5] == 56 && b[6] == 15) || (b[5] == 40 && b[6] == 1)) &&
	       !memcmp(b + 7, ids, sizeof(ids));
}

// Mirror only the volatile unicast WRITE subset of k230d_uart.c.
static bool ed_calibration_write(const u8 *b, size_t n)
{
	u8 sum = 0;
	int i;

	if ((n != 8 && n != 9) || b[0] != 255 || b[1] != 255 ||
	    b[2] < 10 || b[2] > 34 || b[2] % 10 > 4 ||
	    b[3] != n - 4 || b[4] != 3)
		return false;
	for (i = 2; i < n; i++)
		sum += b[i];
	if (sum != 255)
		return false;
	if (n == 8)
		return b[5] == 40 && b[6] <= 1;
	return (b[5] == 42 && b[7] < 16) || b[5] == 44 || b[5] == 46 ||
	       (b[5] == 50 && b[6] == 10 && b[7] == 20);
}

static int ed_open(struct inode *inode, struct file *file)
{
	struct gpio_chip *chip;
	struct gpio_desc *line;
	struct uart_port *port = ed_port();
	struct tty_struct *tty;
	int ret = 0;

	if (!port)
		return -ENODEV;
	tty = tty_port_tty_get(&port->state->port);
	if (!tty)
		return -ENXIO;
	if (tty_get_baud_rate(tty) != 1000000)
		ret = -EINVAL;
	tty_kref_put(tty);
	if (ret)
		return ret;
	chip = gpiochip_find(NULL, ed_gpio_match);
	if (!chip)
		return -ENODEV;
	mutex_lock(&bus_lock);
	if (de) {
		ret = -EBUSY;
		goto out;
	}
	line = gpiochip_request_own_desc(chip, ED_DE, "easyduck-uart1",
					 GPIO_ACTIVE_HIGH, GPIOD_OUT_LOW);
	if (IS_ERR(line)) {
		ret = PTR_ERR(line);
		goto out;
	}
	de = line;
out:
	mutex_unlock(&bus_lock);
	return ret;
}

static int ed_release(struct inode *inode, struct file *file)
{
	mutex_lock(&bus_lock);
	gpiod_set_raw_value(de, 0);
	gpiod_direction_input(de);
	gpiochip_free_own_desc(de);
	de = NULL;
	mutex_unlock(&bus_lock);
	return 0;
}

// Preserve the existing direction API for the ordinary tty write path.
static long ed_ioctl(struct file *file, unsigned int op, unsigned long arg)
{
	struct gpiohandle_data value;

	if (op != GPIOHANDLE_SET_LINE_VALUES_IOCTL)
		return -ENOTTY;
	if (copy_from_user(&value, (void __user *)arg, sizeof(value)))
		return -EFAULT;
	if (value.values[0] > 1)
		return -EINVAL;
	mutex_lock(&bus_lock);
	gpiod_set_raw_value(de, value.values[0]);
	mutex_unlock(&bus_lock);
	return 0;
}

static ssize_t ed_write(struct file *file, const char __user *buf,
			size_t count, loff_t *pos)
{
	struct uart_port *port;
	unsigned long flags;
	u8 frame[ED_MAX];
	u64 deadline;
	int i, ret = -EBUSY;

	if (count != 8 && count != 9 && count != ED_MAX)
		return -EINVAL;
	if (copy_from_user(frame, buf, count))
		return -EFAULT;
	if (!ed_read(frame, count) && !ed_calibration_write(frame, count))
		return -EINVAL;
	mutex_lock(&bus_lock);
	port = ed_port();
	if (!port) {
		ret = -ENODEV;
		goto out;
	}
	// Never interleave with tty output. No sleeping calls or copies under
	// this lock. At 1 Mbaud, 8N1, the longest request takes 230 us.
	uart_port_lock_irqsave(port, &flags);
	if (!port->state->xmit.buf || !uart_circ_empty(&port->state->xmit) ||
	    port->x_char || !(serial_port_in(port, UART_LSR) & UART_LSR_TEMT))
		goto unlock;
	deadline = ktime_get_ns() + ED_TURN_US * NSEC_PER_USEC;
	gpiod_set_raw_value(de, 1);
	// The Lite reports a 16-byte FIFO. Wait for THRE before the tail.
	for (i = 0; i < count; i++) {
		if (i == 16) {
			while (!(serial_port_in(port, UART_LSR) & UART_LSR_THRE)) {
				if (ktime_get_ns() >= deadline) {
					ret = -ETIMEDOUT;
					goto receive;
				}
				cpu_relax();
			}
		}
		serial_port_out(port, UART_TX, frame[i]);
		port->icount.tx++;
	}
	ret = count;
	while (!(serial_port_in(port, UART_LSR) & UART_LSR_TEMT)) {
		if (ktime_get_ns() >= deadline) {
			ret = -ETIMEDOUT;
			break;
		}
		cpu_relax();
	}
receive:
	gpiod_set_raw_value(de, 0);
unlock:
	uart_port_unlock_irqrestore(port, flags);
out:
	mutex_unlock(&bus_lock);
	return ret;
}

static const struct file_operations ed_ops = {
	.owner = THIS_MODULE,
	.open = ed_open,
	.release = ed_release,
	.write = ed_write,
	.unlocked_ioctl = ed_ioctl,
	.llseek = no_llseek,
};

static struct miscdevice ed_dev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "easyduck-uart1",
	.fops = &ed_ops,
	.mode = 0600,
};

static int __init ed_init(void)
{
	if (!of_machine_is_compatible("canaan,canmv-k230d-lushanpi-lite") ||
	    !ed_port())
		return -ENODEV;
	return misc_register(&ed_dev);
}

static void __exit ed_exit(void)
{
	misc_deregister(&ed_dev);
}
module_init(ed_init);
module_exit(ed_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("EasyDuck K230D UART1 short read and calibration turnaround");
