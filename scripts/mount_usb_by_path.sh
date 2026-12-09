#!/usr/bin/env bash
# Monta tutte le partizioni USB usando /dev/disk/by-path/, così chiavette
# con lo stesso UUID finiscono comunque in cartelle distinte (via udisks).
set -u

echo "=== Montaggio USB per porta ==="

shopt -s nullglob
paths=(/dev/disk/by-path/*-usb-*-part[0-9]*)
if [ "${#paths[@]}" -eq 0 ]; then
  echo "Nessuna partizione USB trovata in /dev/disk/by-path/"
  exit 0
fi

mounted=0
already=0
failed=0

for link in "${paths[@]}"; do
  [ -e "$link" ] || continue
  # Salta i link strani tipo "part:" se presenti
  case "$link" in
    *':') continue ;;
  esac

  real="$(readlink -f "$link" 2>/dev/null || true)"
  [ -n "$real" ] || continue
  [ -b "$real" ] || continue

  short="${link##*/}"
  # Esempio: platform-xhci-hcd.1-usb-0:2.2.1:1.0-scsi-0:0:0:0-part1
  port="$(printf '%s\n' "$short" | sed -n 's/.*-usb-\(.*\)-scsi-.*/\1/p')"
  [ -n "$port" ] || port="$short"

  if findmnt -n -S "$real" >/dev/null 2>&1; then
    mp="$(findmnt -n -o TARGET -S "$real" 2>/dev/null | head -1)"
    echo "Già montata  porta $port  ->  $mp"
    already=$((already + 1))
    continue
  fi

  echo -n "Montaggio   porta $port  ($real) ... "
  # -o ro: sola lettura, come richiesto dallo script di estrazione
  out="$(udisksctl mount -b "$link" -o ro 2>&1)"
  rc=$?
  if [ $rc -eq 0 ]; then
    echo "OK"
    echo "  $out"
    mounted=$((mounted + 1))
  else
    echo "ERRORE"
    echo "  $out"
    failed=$((failed + 1))
  fi
done

echo
echo "--- Riepilogo ---"
echo "Nuove: $mounted"
echo "Già montate: $already"
echo "Errori: $failed"
echo
echo "Montate ora:"
lsblk -o NAME,TRAN,SIZE,MOUNTPOINT,FSTYPE | awk 'NR==1 || /sd|NAME/'

exit $([ "$failed" -eq 0 ] && echo 0 || echo 1)
