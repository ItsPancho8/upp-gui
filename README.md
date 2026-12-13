# upp-gui

A small Qt front-end for [UPP (Uplift Power Play)](https://github.com/sibradzic/upp)
that makes the useful Radeon PowerPlay table fields editable without typing
`upp` commands by hand.

<img width="1210" height="1038" alt="image" src="https://github.com/user-attachments/assets/f7b0dc1d-bc3c-4b57-8e68-c7390b385902" />
Powerplay table on RX 6700 XT.

<img width="1210" height="1038" alt="image" src="https://github.com/user-attachments/assets/8e589d74-f72c-4685-a28e-8bedfb739aaa" />

<img width="1210" height="1124" alt="image" src="https://github.com/user-attachments/assets/c21c4a75-0d4e-415d-ba54-1a0bfe99165a" />

Profile / Startup tab on RX 6700 XT, with a saved profile for RX 5700 XT.

Built and tested on:

- CachyOS (Arch)
- AMD Radeon RX 6700 XT (Navi 22)
- AMD Radeon RX 5700 XT (Navi 10)
- PyQt6 6.12, UPP (bundled + system copy)
- Also validated against real UPP test tables for Polaris, Vega 10, Vega 20,
  Navi 1x, Navi 3x, Navi 4x and Arcturus

The table editor is generation-aware and is intended to work on every AMD
generation supported by UPP; see [GPU support](#gpu-support).

## What it does

The app edits the card's soft PowerPlay table. It also has saved profiles, an
optional autostart/software-boot profile, Light/Dark/AMOLED Black themes (with
neutral, AMD, NVIDIA and Intel accent variants), full GPU sensor readouts
(including VRAM temperature, usage and memory busy), a tray icon with an
optional close-to-tray behavior, and a "Restore default GPU values" action.

Every editable field includes a short recommendation: undervolt guidance for
voltage fields, and power-saving guidance for clocks, current limits, fan and
temperature limits. TDP is the overall board cap, so it is intentionally
excluded from the per-option power-saving tips.

### PowerPlay table (UPP)

The card's soft PowerPlay table is read from
`/sys/class/drm/cardN/device/pp_table`, edited with UPP, then optionally
uploaded back to the GPU's SMU firmware. The GUI reads the table header and
selects the matching field map, so it does not blindly write Navi 22 offsets
into a Navi 3x/4x table.

| Group | Navi 1x/2x | Navi 3x/4x | Vega 10 / Polaris / Arcturus |
|---|---|---|---|
| Voltage | Max/Min GPU core (VDDGFX), Max/Min SoC, Vmin at high temp | Default/Boost max voltage limits | Vega 10/Polaris voltage indexes are not mapped; Arcturus exposes min/max GFX/SOC clamps |
| VRAM DPM | Per-state UCLK, MVDD, VDDCI | Per-state UCLK, VMEMP, VDDIO | Not exposed |
| Power | AC/DC board power limit, GFX/SoC TDC, edge temperature limit | AC/DC board power limit, VR TDC, edge temperature limit | Legacy TDP/TDC/temperature limits; Arcturus socket power/TDC |
| Fan | Start/stop/target temperature, max RPM (scalars) | Same values, per temperature sensor (the active sensor 2 entry is used) | Legacy fan table; Arcturus has none |

Table edits are runtime-only: a reboot re-reads the VBIOS and restores
defaults. The GUI makes a backup in
`~/.local/share/upp-gui/backups/` before every upload, and there is a
"Restore backup..." button.

### VRAM DPM states (PowerUPP-style)

The **Memory (VRAM DPM)** group has one tab per memory state. DPM 0 is idle;
Navi 1x/2x have states 0-3, Navi 4x has 0-5. The fields follow
[azeam/powerupp](https://github.com/azeam/powerupp):

| Field | Unit | Navi 1x/2x table entry | Navi 3x/4x table entry |
|---|---|---|---|
| MVDD / VMEMP voltage | mV, stored as 0.25 mV steps | `MemMvddVoltage/0...3` | `MemVmempVoltage/0...5` |
| VDDCI / VDDIO voltage | mV, stored as 0.25 mV steps | `MemVddciVoltage/0...3` | `MemVddioVoltage/0...5` |
| Clock frequency | MHz (same as `OD_MCLK`) | `FreqTableUclk/0...3` | `FreqTableUclk/0...5` |

These are per-state requests to the firmware, not a guarantee. On RDNA the
SMU sometimes ignores voltage changes; a lower frequency is more likely to
take effect. Lowering MVDD/VMEMP or VDDCI/VDDIO too far can silently corrupt
data. Run a memory test (for example `memtest_vulkan` or OCCT's VRAM test)
after every change and raise the value back if anything fails.

### GPU support

The table header (`format_revision.content_revision`) selects the field map:

| Family | Examples | Table editing |
|---|---|---|
| Navi 10/12/14 (RDNA 1) | RX 5700 XT, RX 5600 XT, RX 5500 XT | Full mapped set (voltage clamps, power/TDC, fan, DPM) |
| Navi 2x (RDNA 2) | RX 6800/6900, RX 6700 XT, RX 6600 | Full mapped set |
| Navi 3x (RDNA 3) | RX 7900 XTX, RX 7800 XT, RX 7600 | Full mapped set with VMEMP/VDDIO names |
| Navi 4x (RDNA 4) | RX 9070 XT, RX 9060 XT | Full mapped set, DPM 0-5 |
| Vega 20 | Radeon VII | Voltage, power, fan and UCLK DPM; per-state memory voltage not mapped |
| Vega 10 | Vega 56/64 | Power/TDC/temperature limits, fan table, OverDrive clock ceilings; voltage indexes not mapped |
| Polaris | RX 480/580 | Legacy PowerTune power/TDC/temperature, fan table, OverDrive clock ceilings; voltage indexes not mapped |
| Arcturus | Radeon Instinct MI100 | Socket power, TDC, temperature limits and voltage clamps; no fan table |

The header revisions currently mapped are 7.1, 8.1, 11.0, 12.0, 13.0, 14.0,
15.0, 16.0, 18.0, 19.0, 20.0, 21.0, 22.0 and 23.0. A new revision still
loads and can be saved/dumped, but the GUI shows no mapped controls until a
field map is added.

For newer cards, a distribution UPP may be too old to decode the table. The
GUI tries the system `upp` first and automatically switches to the bundled
copy in `vendor/` when that can read the table.

### Saved profiles and software boot

The **Profiles / startup** tab stores named table snapshots:

- Profiles are grouped by the GPU they were saved on. The selected installed
  card's group opens first; profiles for other GPUs appear in separate
  collapsed groups, labelled as installed-but-not-selected or not installed.
  They can be selected for viewing or deletion, but loading, updating or
  applying one is refused until that GPU is installed and selected in the top
  bar.
- **Save current as profile...** stores the complete edited PowerPlay table
  (not just the fields changed in this session) in
  `~/.local/share/upp-gui/profiles.json`, together with the GPU family and PCI
  slot.
- **Load into editor** loads a profile without touching the GPU.
- **Apply to GPU** writes the profile's table to the card.
- **Set as default (software boot)** marks the profile that autostart should
  apply.
- **Open profiles folder** opens the folder that contains the JSON data and
  automatic backups.

Autostart is a normal user-level XDG desktop file at
`~/.config/autostart/upp-gui.desktop`; it does not install a root service. It
runs the app with `--autostart` (through the installed launcher or the source
file, depending on how upp-gui was started). If "Launch upp-gui in the system
tray when I log in" and "apply the default profile" are enabled, the app starts
at login in the system tray and applies the selected profile through the same
pkexec/sudo path as a manual apply. Clicking the tray icon opens the window;
the tray menu can apply the default profile again or quit.

The **System tray** group in the Profiles / startup tab has an option that
controls the window's close button. When "Always close the window to the
system tray instead of quitting" is checked (the default), closing the window
leaves upp-gui running in the tray. Unchecked, the close button quits the app.
The tray menu's Quit item always exits. The tray icon is created whenever the
desktop provides one, so the option works for both manual and autostart
launches. If no system tray is available, closing the window quits directly.

On first run the app shows a short reminder to save the current stock state as
a profile before changing anything. It is shown once and the answer is
remembered in the settings file.

#### If a software-boot profile crashes or hangs the desktop

1. Switch to a text console with **Ctrl+Alt+F3** (or boot into recovery mode).
2. Remove the autostart file:

   ```bash
   rm ~/.config/autostart/upp-gui.desktop
   ```

3. Alternatively start once with `upp-gui --safe-mode` (from the source
   folder: `python3 upp_gui.py --safe-mode`); safe mode never applies a profile
   at startup. Then turn the option off in the Profiles tab.

To disable only the automatic profile load while keeping the autostart entry,
edit `~/.local/share/upp-gui/settings.json` and set
`"load_default_on_start": false` (deleting that file is also safe; it only
contains preferences). A reboot always restores the VBIOS PowerPlay table. If
the desktop itself is unstable, boot with `amdgpu.ppfeaturemask=0` to disable
OverDrive writes for that boot.

#### Applied-state markers

The badge next to each PowerPlay field is based on the live GPU table, not on
the file you opened. **on GPU** means the shown value matches what the card
currently reports; **not applied** means it differs. "Apply to copy only"
changes the file and intentionally leaves those values marked "not applied".
Loading a saved `.bin` therefore no longer pretends its values are already
active on the GPU.

## Install / run

```bash
# Ubuntu / Debian
sudo apt install python3-pyqt6 policykit-1

# Fedora
sudo dnf install python3-pyqt6 polkit

# Arch / CachyOS / Manjaro
sudo pacman -S python-pyqt6 polkit

# openSUSE
sudo zypper install python3-PyQt6 polkit
```

### Install as a desktop application

From the project folder, install it for the current user:

```bash
./install.sh
```

Or install it system-wide (usually needs root):

```bash
sudo ./install.sh --system
```

Running `sudo ./install.sh` without an explicit mode also installs system-wide;
do not use `sudo` for a per-user install. The installer copies the Python
program and bundled UPP into `<prefix>/lib/upp-gui`, creates the `upp-gui`
launcher, and installs the desktop entry and icon. The default prefixes are
`~/.local` for a user install and `/usr/local` for a system install. Launch it
from the application menu or run:

```bash
upp-gui
```

If the menu entry does not appear immediately on KDE Plasma, log out and back
in, or run `kbuildsycoca6` as your desktop user.

Useful installer options:

```bash
./install.sh --prefix /opt/upp-gui  # custom prefix
PYTHON=/path/to/python ./install.sh # embed a specific interpreter (e.g. venv)
DESTDIR=/tmp/stage ./install.sh --system --prefix /usr --skip-deps
```

### Uninstall

Use `uninstall.sh` to remove an installation:

```bash
./uninstall.sh                  # remove the per-user copy
sudo ./uninstall.sh --system    # remove the system-wide copy
./uninstall.sh --dry-run        # show what would be removed
./uninstall.sh --purge          # also delete profiles, backups and settings
```

`./install.sh --uninstall` is a shortcut for `./uninstall.sh`. Removing the app
deletes its launcher, desktop entry, autostart entry, icon files and application
files. Profiles, backups and settings in `~/.local/share/upp-gui` are kept
unless `--purge` is used.

### Run from the Python source

The Python version remains available without installing anything:

```bash
cd upp-gui
python3 upp_gui.py
```

On a distribution with no PyQt6 package, create a virtual environment instead:

```bash
python3 -m venv .venv
.venv/bin/pip install PyQt6
.venv/bin/python upp_gui.py
```

UPP itself is bundled in `vendor/`, so `pip install upp` is not required. If a
system `upp` is on `$PATH` it is preferred, and the bundled copy is used
automatically when the system version cannot decode the loaded table.

Root actions (writing sysfs) use `pkexec`, so approve the polkit prompt. If
`pkexec` is unavailable, launch the app with `sudo python3 upp_gui.py` (or
`sudo upp-gui` for an installed copy).

### Desktop launcher and icon

The installer creates a proper user or system desktop entry and installs PNG
icon sizes into the hicolor icon theme. Plasma picks the PNG that matches the
menu size, so the entry keeps its icon reliably. The SVG source stays in the
application folder. The app
also creates its own user-level desktop entry at
`~/.local/share/applications/upp-gui.desktop` on first start, which gives
Wayland compositors an application ID and icon to match. The generated window
icon is cached under `~/.cache/upp-gui/`.

A generic `upp-gui.desktop` is included for packagers or manual installation.
It expects the `upp-gui` launcher to already be on `$PATH`:

```bash
cp upp-gui.desktop ~/.local/share/applications/
```

The generic file runs the `upp-gui` launcher from `$PATH`; use `install.sh`
instead if you want a self-contained copy with a fixed interpreter path.

## Requirements checklist

1. **Kernel parameter** - OverDrive must be enabled:

   ```
   amdgpu.ppfeaturemask=0xffffffff
   ```

   The relevant bit is `0x4000` (`PP_OVERDRIVE_MASK`). Check with:

   ```bash
   cat /sys/module/amdgpu/parameters/ppfeaturemask
   ```

   With GRUB, add it to `GRUB_CMDLINE_LINUX_DEFAULT` in
   `/etc/default/grub`, then run `sudo update-grub` (Ubuntu/Debian) or
   `sudo grub-mkconfig -o /boot/grub/grub.cfg` (Fedora/Arch). With
   systemd-boot, edit `/boot/loader/entries/*.conf` or
   `/etc/kernel/cmdline` and re-run your boot loader generator.

2. **PyQt6 + polkit** - install the packages listed under
   [Install / run](#install--run). Root writes use `pkexec` and need a running
   polkit agent (KDE/GNOME/XFCE provide one); otherwise run the app with
   `sudo`.

3. **Not on a remote shell** - run it from the desktop session.

4. **UPP** - bundled in `vendor/`; a system `upp` is optional.

## Usage notes

- Read the **Help** tab; every field is explained there in plain language.
- Edge, junction, power, core clock and memory clock stay pinned at the top of
  the PowerPlay tab while you scroll, and are repeated in the Profiles tab.
  Use **Expand** on the sensor strip to show VRAM temperature, fan speed, GPU
  voltage, VRAM usage and memory-controller busy.
- Change one thing at a time. For undervolting, lower a voltage clamp by
  **10-25 mV**, play or stress-test for 20-30 minutes, then try another step.
  If the reported voltage does not move, the firmware is ignoring the field.
- For power savings, lower the board power limit first (for example 10-20 %
  below stock), then cap core/memory clocks or TDC. Fan changes save very
  little power and are mainly for noise.
- If the screen flickers, turns black, or the driver resets, back off
  10-25 mV. Table edits are runtime-only and do not physically damage the
  card, but a too-low power limit with high clocks can be unstable.
- Watch for driver errors while testing:

  ```bash
  journalctl -k -b | grep -iE 'amdgpu.*(error|ring|reset)'
  ```

- "Nothing changed." means exactly that: the app only writes fields whose
  values differ from what the GPU currently reports. This avoids rewriting
  idle clocks that are outside the OverDrive range.
- Uploading a table briefly re-initialises the GPU; the screen may flash.
- Use **Restore default GPU values** to reset the driver's OverDrive state and
  re-upload the VBIOS table without rebooting. It needs root to read the ROM.
- The software-boot profile is applied by the app's autostart file, not by a
  system service. Disable it by unchecking the option or deleting
  `~/.config/autostart/upp-gui.desktop`; see
  [Saved profiles and software boot](#saved-profiles-and-software-boot).

### Themes

The **Theme** selector in the top bar has three base palettes - Light, Dark
and pure-black AMOLED Black - each with a neutral, AMD, NVIDIA or Intel accent
colour (twelve combinations). The selection is cosmetic and is stored in
`~/.local/share/upp-gui/settings.json`.
<img width="1210" height="1124" alt="image" src="https://github.com/user-attachments/assets/14b43e8e-aa7f-468c-988a-3ee25853dc49" />
<img width="1210" height="1124" alt="image" src="https://github.com/user-attachments/assets/a342d5bf-ee2e-4c0f-862c-de045e88f503" />
<img width="1210" height="1124" alt="image" src="https://github.com/user-attachments/assets/d5a41909-e5d7-4b27-816d-c4de10065a3f" />


## Safety / limits

- No warranty. You write to real hardware at your own risk.
- The app warns that memory voltages are board-VRM settings and that table
  voltage fields are often ignored by RDNA firmware.
- Navi 3x/4x table editing is more experimental than Navi 1x/2x: some firmware
  versions use signed tables or enforce tighter checks. If an upload is
  rejected, saved table copies still work as files, but the live driver
  settings are the safer route.
- Per-state VRAM voltage changes can corrupt data without a visible warning.
  Test them, and do not mark an untested profile as the software-boot profile.
- Keep the automatic backups. "Restore backup..." and "Restore default GPU
  values" undo changes without rebooting.

## Files

```
upp-gui/
├── upp_gui.py            the GUI (single file, PyQt6)
├── upp-gui.svg           scalable icon source
├── icons/hicolor/        PNG icon sizes installed for menus
├── upp-gui.desktop       generic launcher for packagers/manual installs
├── install.sh            user/system installer
├── uninstall.sh          per-user/system uninstaller
├── README.md
└── vendor/
    ├── upp/              bundled UPP source (GPL-3.0)
    └── UPP-LICENSE
```

Installed/user data at runtime:

```
~/.local/share/upp-gui/
├── settings.json                theme, default profile, startup/tray options
├── profiles.json                saved table snapshots and GPU metadata
└── backups/                     automatic pre-upload table backups
~/.local/share/applications/upp-gui.desktop   desktop entry and icon match
~/.config/autostart/upp-gui.desktop            only if autostart is enabled
~/.cache/upp-gui/                              generated icon and theme assets
```

## License

The bundled UPP source is GPL-3.0 (see `vendor/UPP-LICENSE`). This GUI is
distributed under the same license.
