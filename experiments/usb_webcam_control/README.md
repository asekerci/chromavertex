# USB webcam + control over a single cable

An extension of the `usb_webcam` experiment. Adds a CDC-ACM interface to the USB
device so we can control the camera's settings while it runs. Includes an app
for controlling the camera settings and viewing the results.

The board shows up as a regular USB webcam (UVC) plus a serial port (CDC-ACM)
for changing camera settings while it streams, all over one USB cable. Design
details and decisions: [](docs/decisions.md).

# Build and flash
- install and get idf.py working
- plug the board into the USB-OTG port
- while holding the BOOT button, press and release RESET
- run:

```sh
idf.py set-target esp32s3
idf.py build
idf.py flash
```

# Run
Press and release RESET once flashing is done to get the board out of flash
mode. The firmware is now running.

To change settings and capture stills, run the
`camctrl` TUI (needs [uv](https://docs.astral.sh/uv/), ffmpeg and ffplay):

```sh
cd camctrl && uv run camctrl.py
```

camctrl streams the camera feed. `/dev/video0` can't be opened by another viewer
while camctrl is running, so instead open via http, eg. with `ffplay`:

```sh
ffplay -fflags nobuffer -f mpjpeg http://127.0.0.1:8090/
```

Press `c` to capture a still while the video plays. It saves the camera's JPEG
and a JSON file with the device's current settings to `./captures/`. See
`uv run camctrl.py --help` for more info.


# Troubleshooting
- `dmesg` after plugging into USB-OTG should show `Found UVC 1.50 device ESP
  UVC Device (303a:8001)` and `cdc_acm 1-x:1.2: ttyACM0: USB ACM device`.
- `ls /dev/video* /dev/ttyACM*`: check which device numbers you got.




--------

# Design notes and decisions

## One cable: UVC + CDC-ACM composite device

Video and control share one USB-OTG connection.

Alternative: two cables (video over USB-OTG, control over the USB-UART). A UART
chip fried on one of my dev boards while two cables were plugged in. Unclear if
that was the cause, but not worth repeating.


## Vendored `usb_device_uvc`

Copy (AKA vendor) `espressif/usb_device_uvc` 1.3.1 (esp-iot-solution @
`6a11ddd`) into `components/usb_device_uvc/` and patch it. The registry
dependency is removed from `main/idf_component.yml`. The component hardcodes its
descriptors, so changing them means owning the source.

Alternative: a hand-written TinyUSB app. It would mean re-implementing the
streaming task, PHY handling and frame config, with no benefit.

Details:
- The component's own `idf_component.yml` is kept, so tinyusb and
  cmake_utilities still resolve, and the file records where the copy came from.
- The patch is ~60 lines across `Kconfig`, `tusb/tusb_config.h` and
  `tusb/usb_descriptors.{h,c}`, all behind `CONFIG_UVC_ENABLE_CDC` (default
  `y`), so it is easy to rebase onto newer versions.
- All descriptor lengths come from TinyUSB macros (`TUD_CDC_DESCRIPTOR`,
  `TUD_CDC_DESC_LEN`), so there is no hand arithmetic.
- tinyusb compiles `cdc_device.c` unconditionally. `CFG_TUD_CDC=1` is all it
  takes to enable it. `CFG_TUD_CDC_TX/RX_BUFSIZE` have no default in 0.19.0~3
  and must be defined (64 B each).
- The component defines strong `tud_mount_cb`/`tud_umount_cb`/
  `tud_suspend_cb`/`tud_resume_cb` and the video callbacks. App code must not
  redefine them. CDC weak callbacks (`tud_cdc_rx_cb`, ...) are fine.
- **Gotcha:** if a registry component that depends on
  `espressif/usb_device_uvc` is ever added, the registry copy comes back and
  duplicate-symbol link errors follow. Fix with an `override_path` to
  `components/usb_device_uvc`.


## PID bumped to 0x8001

This stops Windows from reusing a cached video-only driver binding for 0x8000.
It's a test PID, which is fine for a hobby project. `CONFIG_TUSB_PID` is set in
both `sdkconfig` and `sdkconfig.defaults`.


## Serial protocol

Line-based ASCII, lowercase, space-separated, one command per line (LF, CRLF
tolerated). Exactly one reply line per command. Empty lines are ignored.

**Rejected (for now): standard UVC Processing Unit controls.** These would
let `v4l2-ctl` and any webcam app change settings without a custom tool. But
they need more descriptor surgery plus GET_CUR/MIN/MAX/RES/DEF/SET_CUR
handling. I'm also not sure if all camera settings would be supported.


## camctrl (host TUI)

Textual (python TUI) app, run with uv, using pyserial (which handles raw mode).
CDC ignores baud. I like TUIs, and prefer doing stuff in the terminal as much as
possible, eliminating GUI frameworks/graphical environment quirks.
