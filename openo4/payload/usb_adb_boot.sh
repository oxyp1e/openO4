#!/system/bin/sh
# openO4 — boot-time root-ADB enable.
# Installed to /vendor/bin/usb_adb_boot.sh, labeled u:object_r:system_file:s0, mode 0755.
# Started by a /vendor init service (seclabel u:r:dji_services:s0) late in boot.
# Mirrors the proven runtime enable: root adbd + free port 5037 + switch the USB
# composite to the ADB config, reverting to no-ADB on failure. Reversible by
# restoring the stock vendor image.
LOG=/tmp/usb_adb.log
USBADB=rndis,mass_storage,bulk,acm,adb
USBNOADB=rndis,mass_storage,bulk,acm

echo "=== $(date) usb_adb_boot start (uptime $(cut -d. -f1 /proc/uptime)s) ===" >> "$LOG"

# Let DJI services (and the adb client that grabs 5037) settle before we switch.
sleep 20

setprop service.adb.root 1
setprop service.adb.tcp.port 5555

# adbd aborts if its smartsocket port 5037 is already held by a DJI-left adb client.
/system/bin/adb kill-server 2>/dev/null
for p in $(ps -A | grep -E ' adb$' | tr -s ' ' | cut -d' ' -f2); do kill -9 "$p" 2>/dev/null; done
sleep 1

# Unbind, then bind with the ADB composite.
setprop sys.usb.config none
sleep 2
setprop sys.usb.config "$USBADB"

i=0; ok=0
while [ "$i" -lt 25 ]; do
    sleep 1
    st=$(getprop init.svc.adbd)
    us=$(getprop sys.usb.state)
    if [ "$st" = "running" ] && [ "$us" = "$USBADB" ] && [ -e /dev/usb-ffs/adb/ep2 ]; then
        ok=1; break
    fi
    i=$((i + 1))
done
echo "adbd=$st usb_state=$us ok=$ok waited=${i}s" >> "$LOG"

if [ "$ok" != "1" ]; then
    echo "adb composition failed; reverting to $USBNOADB" >> "$LOG"
    setprop sys.usb.config none
    sleep 2
    setprop sys.usb.config "$USBNOADB"
fi

echo "=== $(date) usb_adb_boot end ===" >> "$LOG"
