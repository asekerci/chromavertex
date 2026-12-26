# USB UVC WebCam Example

A modified version of `idf.py create-project-from-example "espressif/usb_device_uvc=1.1.2:usb_webcam"`

Makes the board appear as a standard UVC webcam over USB.

Modifications to the espressif code:
- remove 'eye' LCD stuff
- remove multiple board support - just work with our hardware

# Quick start
- install and get idf.py working
- plug in the board to the USB-UART port
- run:

```sh
idf.py set-target esp32s3
idf.py build
idf.py flash monitor  # note: ctrl+] to exit monitor
```

- if successful, you should see something like this in the console:
   - `I (521) usbd_uvc: UVC Device Start, Version: 1.3.1`
- exit the monitor, unplug from the USB-UART port, and plug into the USB-OTG
  port instead
- run something that uses a webcam, eg:

```sh
ffplay /dev/video0
ffplay /dev/video0 -video_size 640x480
ffplay /dev/video0 -video_size 320x240
```

# troubleshooting
- After plugging into the USB-OTG port, check `dmesg`. You should see something
  like:

   ```
   [1234.626693] usb 1-3: Product: ESP UVC Device
   [1234.626697] usb 1-3: Manufacturer: Espressif
   [1234.626701] usb 1-3: SerialNumber: 12345678
   [1234.668493] mc: Linux media interface: v0.10
   [1234.682704] videodev: Linux video capture interface: v2.00
   [1234.693714] usb 1-3: Found UVC 1.50 device ESP UVC Device (303a:8000)
   [1234.708885] usbcore: registered new interface driver uvcvideo
   ```

- run `ls /dev/vid*`. Are there any/multiple devices listed?
