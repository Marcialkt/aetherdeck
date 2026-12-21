#!/usr/bin/env bash
# Optional tuning for a Raspberry Pi 3/4 running AetherDeck. Run ONCE:  sudo bash scripts/optimize-pi.sh
# Everything is reversible: delete the files it creates and reboot.
set -e
[ "$(id -u)" = 0 ] || { echo "Run it with sudo"; exit 1; }
SERVICE="${AETHERDECK_SERVICE:-aetherdeck}"

echo "1/4 CPU always at full speed (the 'ondemand' governor ramps up too late and drops samples)"
cat > /etc/systemd/system/cpu-performance.service <<'EOF'
[Unit]
Description=CPU at full speed (SDR)
[Service]
Type=oneshot
ExecStart=/bin/sh -c 'for g in /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do echo performance > $g; done'
RemainAfterExit=yes
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now cpu-performance.service

echo "2/4 Give the panel priority over non-real-time work"
mkdir -p "/etc/systemd/system/$SERVICE.service.d"
cat > "/etc/systemd/system/$SERVICE.service.d/performance.conf" <<'EOF'
[Service]
Nice=-3
CPUWeight=300
IOWeight=300
Environment=OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MALLOC_ARENA_MAX=2
EOF

echo "3/4 More USB buffer memory for two SDRs at once (16 MB -> 64 MB)"
echo 64 > /sys/module/usbcore/parameters/usbfs_memory_mb
cat > /etc/udev/rules.d/90-usbfs-memory.rules <<'EOF'
ACTION=="add", SUBSYSTEM=="usb", RUN+="/bin/sh -c 'echo 64 > /sys/module/usbcore/parameters/usbfs_memory_mb'"
EOF

echo "4/4 Keep the system journal from wearing out the SD card (max 150 MB)"
mkdir -p /etc/systemd/journald.conf.d
printf '[Journal]\nSystemMaxUse=150M\nMaxRetentionSec=14day\n' > /etc/systemd/journald.conf.d/sdr.conf
systemctl restart systemd-journald

systemctl daemon-reload
systemctl restart "$SERVICE"
echo
echo "Done. Governor: $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor) · USB: $(cat /sys/module/usbcore/parameters/usbfs_memory_mb) MB"
