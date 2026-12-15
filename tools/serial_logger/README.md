# Serial Logger

> [!WARNING]
> **Deprecated:** This standalone script is deprecated. Use `ents log` from the
> `ents` Python package instead (for example,
> `ents log --stm32 /dev/ttyUSB0 --esp32 /dev/ttyUSB1 --log-dir logs/`).

Logs concurrent serial output at `115200` baud from ENTS-tock boards (`stm32` and `esp32`) to timestamp-prefixed `.txt` files using a YAML device configuration.

## Features

- Maps named nodes to `stm32` and/or `esp32` serial ports (or persistent Linux `udev` symlinks) via YAML.
- Creates timestamp-prefixed text log files (`<YYYY-MM-DD_HH-MM-SS>_<node>_<stm32|esp32>.txt`) per session without overwriting previous captures.
- Prefixes each captured serial line with an ISO-8601 timestamp (can be disabled for raw line output).
- Handles automatic port reconnection across board resets and provides port discovery (`--list-ports`).

## Setup

Create a virtual environment and install the dependencies:

```bash
cd tools/serial_logger
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Copy the template configuration file and edit it for your connected devices:

```bash
cp config.template.yaml config.yaml
```

## Configuration

The YAML file configures the output directory, line timestamping, and `devices`, which maps each node name to its `stm32` and/or `esp32` serial port (baud rate is fixed at `115200`):

```yaml
log_dir: logs
timestamp_lines: true

devices:
  node1:
    stm32: /dev/ttyUSB0
    esp32: /dev/ttyUSB1
  node2:
    stm32: /dev/ttyUSB2
    esp32: /dev/ttyUSB3
```

| Field | Default | Description |
| --- | --- | --- |
| `log_dir` | `logs` | Directory where timestamp-prefixed `.txt` files are saved (resolved from the current working directory unless `--log-dir` is passed). |
| `timestamp_lines` | `true` | Prefix each captured line with `[YYYY-MM-DDTHH:MM:SS.mmm±HH:MM]`. |
| `devices` | *(required)* | Mapping from node name (for example, `node1`) to a dict defining `stm32` and/or `esp32` serial port paths. |

## Configuring udev Rules (Linux)

Kernel serial device names such as `/dev/ttyUSB0` or `/dev/ttyUSB1` are assigned dynamically in the order devices enumerate and can change across reboots, USB hub resets, or replugs. This is especially noticeable when both the Wio-E5 onboard CP2102N (STM32 UART) and an external CP2102N USB-to-UART adapter share the same vendor and product ID (`10c4:ea60`). Configuring Linux `udev` rules matches each adapter by its unique USB serial number to create persistent symlinks (for example `/dev/ents_node1_stm32` and `/dev/ents_node1_esp32`).

### 1. Find the Serial Number of Each CP2102N

Plug in your boards and run `--list-ports` to view connected ports and USB serial numbers:

```bash
python3 serial_logger.py --list-ports
```

Or inspect `udev` properties directly for a connected device (for example `/dev/ttyUSB0`):

```bash
udevadm info -q property -n /dev/ttyUSB0 | grep -E "ID_VENDOR_ID|ID_MODEL_ID|ID_SERIAL_SHORT|ID_PATH"
```

Note the `ID_SERIAL_SHORT` (or `Serial:` from `--list-ports`) for the Wio-E5 onboard CP2102N and for your external CP2102N adapter.

### 2. Create a udev Rules File

Create `/etc/udev/rules.d/99-ents-serial.rules` using the template below, replacing `<WIO_E5_CP2102N_SERIAL>` and `<EXTERNAL_CP2102N_SERIAL>` with the serial numbers found above:

```udev
# STM32 UART via onboard CP2102N on the Wio-E5
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", ATTRS{serial}=="<WIO_E5_CP2102N_SERIAL>", SYMLINK+="ents_node1_stm32", MODE="0660", GROUP="dialout", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"

# External CP2102N USB-to-UART bridge (e.g., ESP32 UART)
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", ATTRS{serial}=="<EXTERNAL_CP2102N_SERIAL>", SYMLINK+="ents_node1_esp32", MODE="0660", GROUP="dialout", TAG+="uaccess", ENV{ID_MM_DEVICE_IGNORE}="1"
```

> [!NOTE]
> - On Arch Linux, the serial device group is `uucp` instead of `dialout`. Including `TAG+="uaccess"` also grants access to the active local desktop session on systemd-based distributions.
> - `ENV{ID_MM_DEVICE_IGNORE}="1"` prevents `ModemManager` from probing newly connected serial adapters and corrupting initial boot output.
> - If an adapter lacks a unique serial number, replace `ATTRS{serial}=="..."` with `KERNELS=="<usb-port-path>"` (found via `udevadm info -a -n /dev/ttyUSB0`).

### 3. Add Your User to the Serial Group

On Ubuntu/Debian:

```bash
sudo usermod -aG dialout "$USER"
```

On Arch Linux:

```bash
sudo usermod -aG uucp "$USER"
```

Log out and back in (or reboot) if your group membership changed.

### 4. Reload Rules and Verify Symlinks

```bash
sudo udevadm control --reload-rules
sudo udevadm trigger --subsystem-match=tty
ls -l /dev/ents_*
```

Once `/dev/ents_node1_stm32` and `/dev/ents_node1_esp32` appear as symlinks pointing to `/dev/ttyUSB*`, reference them in `config.yaml`:

```yaml
devices:
  node1:
    stm32: /dev/ents_node1_stm32
    esp32: /dev/ents_node1_esp32
```

## Usage

Start logging with `config.yaml` in the current working directory:

```bash
python3 serial_logger.py
```

Press `Ctrl+C` (`SIGINT`) or send `SIGTERM` to flush any buffered bytes and exit cleanly.

Common options:

```bash
# Use an explicit config file and custom output directory
python3 serial_logger.py --config config.yaml --log-dir ./captures

# Disable per-line timestamps inside the text files
python3 serial_logger.py --no-line-timestamps

# Exit if a configured port is unavailable instead of waiting to reconnect
python3 serial_logger.py --no-reconnect

# List detected serial ports and USB serial numbers
python3 serial_logger.py --list-ports
```

## Output Files

Each configured stream writes to a separate `.txt` file under `log_dir` prefixed with the session start timestamp:

```text
logs/
├── 2026-12-08_09-45-00_node1_esp32.txt
├── 2026-12-08_09-45-00_node1_stm32.txt
├── 2026-12-08_09-45-00_node2_esp32.txt
└── 2026-12-08_09-45-00_node2_stm32.txt
```

If a file with the same timestamp already exists, a numeric suffix (`_1`, `_2`, ...) is added so earlier logs are never overwritten. With default `timestamp_lines: true`, each line in the file is formatted as:

```text
[2026-12-08T09:45:01.124-08:00] INFO  Booting Tock application
```
