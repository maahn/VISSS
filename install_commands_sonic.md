# Sonic Installation and Configuration Guide

## PCI Serial Card Setup (if used)

1. **Install kernel headers**:
   ```bash
   sudo apt install linux-headers-$(uname -r)
   ```

2. **Download and install ASIX driver**:
   - Download from [ASIX website](https://www.asix.com.tw/en/support/download)
   - Extract and compile:
     ```bash
     tar -jxvf AX99100_SP_PP_SPI_Linux_Driver_v1.8.0_Source.tar.bz2 
     cd AX99100_SP_PP_SPI_Linux_Driver_v1.8.0_Source/
     make
     sudo insmod ax99100.ko
     ```

3. **Verify installation**:
   ```bash
   dmesg
   ```

4. **Permanent installation**:
   ```bash
   sudo cp ax99100.ko /lib/modules/$(uname -r)/kernel/drivers/tty/serial
   sudo depmod
   ```

5. **Reboot and verify**:
   ```bash
   reboot
   lsmod
   ls /dev/ttyF0
   ```

## Always Required Steps

1. **Add user to dialout group**:
   ```bash
   sudo usermod -a -G dialout visss
   ```

2. **Configure the sonic in the deployment YAML** (VISSS_configuration). The VISSS GUI then
   runs the logger itself, shows a SONIC status panel at the bottom (green = data, red = no
   data, bad data or logger stopped; tooltip shows the reason) and writes `{outdir}/sonic.html`.
   With `outdir`, the GUI also gzips the finished hourly files every hour (replaces the cron job):
   ```yaml
   sonic:
     port: /dev/ttyUSB0           # required, the panel only appears with this block
     tempdir: /data/temp/sonic/   # optional, default shown
     errorfile: /data/sonic_errors.txt  # optional, default shown
     outdir: /data/sail/sonic     # optional, gzip target; omit to not compress
   ```
   There is only one sonic per instrument, however many cameras there are.

3. **Remove the old autostart and cron job** if they exist, otherwise two loggers read the same
   serial port:
   ```bash
   rm -f /home/visss/.config/autostart/sonic_logger.desktop
   crontab -e   # delete the sonic_gzip_files.py line
   ```

## Standalone use (without the GUI)

Both scripts still work on their own:
```bash
python3 /home/visss/VISSS/sonic/sonic_serial_datalogger.py --port /dev/ttyUSB0
python3 /home/visss/VISSS/sonic/sonic_gzip_files.py /data/sail/sonic
```
For unattended standalone use, the old setup is:

1. **Enable autostart**:
   ```bash
   ln -s /home/visss/VISSS/scripts/sonic_logger.desktop /home/visss/.config/autostart/
   ```

2. **Setup cronjob for gzip compression**:
   ```bash
   crontab -e
   # Add this line:
   2 1 * * * python3 /home/visss/VISSS/sonic/sonic_gzip_files.py /data/sail/sonic
   ```
