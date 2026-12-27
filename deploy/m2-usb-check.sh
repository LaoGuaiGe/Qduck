set -eu
if ! systemctl is-active --quiet qduck-usb-network.service; then
    systemctl start --no-block qduck-usb-network.service
elif ! ip -4 -o addr show dev usb0 | grep -Fq ' 192.168.7.1/24 '; then
    ip link set dev usb0 up
    ip -4 address replace 192.168.7.1/24 dev usb0
fi
