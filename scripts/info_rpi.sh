#!/usr/bin/env bash
echo '=== STATO RASPBERRY PI ==='
echo "Host: $(hostname)"
echo "Uptime: $(uptime -p 2>/dev/null || uptime)"
echo "Disco libero: $(df -h / | awk 'NR==2 {print $4 " su " $2}')"
echo "Temperatura CPU: $(awk '{printf "%.1f °C\n", $1/1000}' /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo N/D)"
echo "Bluetooth: $(systemctl is-active bluetooth 2>/dev/null || echo N/D)"

echo
echo '--- Rete ---'
ETH_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '/^[0-9]+: (eth|en)/ {print $4; exit}' | cut -d/ -f1)"
WIFI_IP="$(ip -4 -o addr show scope global 2>/dev/null | awk '/^[0-9]+: (wlan|wl)/ {print $4; exit}' | cut -d/ -f1)"
if [ -n "$ETH_IP" ]; then
  echo "Ethernet: $ETH_IP"
else
  echo "Ethernet: non connessa"
fi
if [ -n "$WIFI_IP" ]; then
  echo "Wi-Fi: $WIFI_IP"
else
  echo "Wi-Fi: non connessa"
fi

echo
echo '--- USB ---'
USB_COUNT="$(lsblk -dn -o TRAN,TYPE 2>/dev/null | awk '$1=="usb" && $2=="disk" {n++} END {print n+0}')"
if [ "$USB_COUNT" -eq 1 ]; then
  echo "Chiavette: 1"
else
  echo "Chiavette: $USB_COUNT"
fi
if [ "$USB_COUNT" -gt 0 ]; then
  lsblk -dn -o NAME,SIZE,TRAN,TYPE,MOUNTPOINT 2>/dev/null | awk '$3=="usb" && $4=="disk" {printf "  /dev/%s  %s\n", $1, $2}'
fi
