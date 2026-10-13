/*
 * SPDX-FileCopyrightText: 2022-2024 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include <stdio.h>
#include <stddef.h>
#include <limits.h>
#include <inttypes.h>
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "esp_timer.h"
#include "esp_log.h"
#include "camera_pin.h"
#include "esp_camera.h"
#include "usb_device_uvc.h"
#include "uvc_frame_config.h"
#include "sdkconfig.h"
#if CONFIG_UVC_ENABLE_CDC
#include "tusb.h"
#endif

static const char *TAG = "usb_webcam";

#define CAMERA_XCLK_FREQ           CONFIG_CAMERA_XCLK_FREQ
#define CAMERA_FB_COUNT            2

#if CONFIG_IDF_TARGET_ESP32S3
#define UVC_MAX_FRAMESIZE_SIZE     (75*1024)
#else
#define UVC_MAX_FRAMESIZE_SIZE     (60*1024)
#endif

typedef struct {
    camera_fb_t *cam_fb_p;
    uvc_fb_t uvc_fb;
} fb_t;

static fb_t s_fb;

// ---- Camera settings, changed from the host over CDC ----
// One row per setting. The setter is found by its offset in sensor_t, so one
// generic handler serves every row. The value the sensor reports is read
// back from camera_status_t; the field's type (int8_t/uint8_t/uint16_t) is
// picked up at compile time by STATUS_KIND.
//
// Ranges are the OV5640's (our sensor), from sensors/ov5640.c; several are
// wider than the generic ranges in sensor.h. Other sensors reject values they
// don't support, which the host sees as "err sensor".
//
// Row order is the re-apply order after a camera restart: auto-mode switches
// come before the manual values they gate (aec before aec_value, agc before
// agc_gain), and wb_mode before awb_gain (the OV5640 awb_gain setter reads
// the stored wb_mode).
//
// Not here on purpose: framesize/pixformat (chosen by the UVC host), raw
// register/PLL/xclk/window access, and autofocus (commands, not settings).

typedef int (*sensor_setter_t)(sensor_t *s, int value);

typedef enum { ST_I8, ST_U8, ST_U16 } status_kind_t;

typedef struct {
    const char *name;
    int min, max;
    size_t setter_offset;   // offsetof(sensor_t, set_xxx)
    size_t status_offset;   // offsetof(camera_status_t, xxx)
    status_kind_t kind;     // type of the camera_status_t field
    int value;              // desired value; SETTING_UNSET until the host sets it
    sensor_setter_t wrap;   // optional: called instead of the sensor_t setter
} cam_setting_t;

#define SETTING_UNSET INT_MIN
// _Generic doesn't evaluate its operand, so the null pointer is never read.
// A field of any other type is a compile error (no default branch).
#define STATUS_KIND(field) _Generic(((camera_status_t *)0)->field, \
    int8_t: ST_I8, uint8_t: ST_U8, uint16_t: ST_U16)
#define SETTING(name_, setter_, min_, max_) \
    { #name_, min_, max_, offsetof(sensor_t, setter_), \
      offsetof(camera_status_t, name_), STATUS_KIND(name_), SETTING_UNSET, NULL }
#define SETTING_WRAP(name_, setter_, min_, max_, wrap_) \
    { #name_, min_, max_, offsetof(sensor_t, setter_), \
      offsetof(camera_status_t, name_), STATUS_KIND(name_), SETTING_UNSET, wrap_ }

// ---- OV5640 long manual exposure ----
// The driver's set_aec_value caps exposure at VTS (total lines per frame,
// 0x380e/0x380f), e.g. 744 lines in the binned modes. The sensor can't expose
// for longer than one frame, so for a longer exposure we lengthen the frame:
// VTS = exposure + margin, which lowers the frame rate. The VTS that
// set_framesize chose is saved after every camera init and put back when the
// exposure fits again or auto exposure is turned on.
#define OV5640_REG_VTS       0x380e
#define OV5640_VTS_MARGIN    4      // lines between exposure and frame end

static int s_default_vts;           // VTS after init; 0 = unknown/not OV5640
static int s_manual_exposure = -1;  // last aec_value from the host; -1 = none

static int ov5640_fit_vts(sensor_t *s, int exposure)
{
    if (s_default_vts <= 0) {
        return 0;
    }
    int vts = exposure + OV5640_VTS_MARGIN;
    if (vts < s_default_vts) {
        vts = s_default_vts;
    }
    if (vts > 0xFFFF) {
        vts = 0xFFFF;
    }
    if (s->get_reg(s, OV5640_REG_VTS, 0xFFFF) == vts) {
        return 0;
    }
    return s->set_reg(s, OV5640_REG_VTS, 0xFFFF, vts);
}

static int set_aec_value_long(sensor_t *s, int value)
{
    s_manual_exposure = value;
    if (s->id.PID != OV5640_PID || s_default_vts <= 0) {
        return s->set_aec_value(s, value);
    }
    if (s->status.aec) {
        // Auto exposure owns the exposure; just store the value (the driver
        // writes it, auto overrides it) without stretching the frame.
        return s->set_aec_value(s, value);
    }
    int cur_vts = s->get_reg(s, OV5640_REG_VTS, 0xFFFF);
    if (value + OV5640_VTS_MARGIN > cur_vts) {
        // Growing: VTS first, the driver clamps exposure to the current VTS.
        return ov5640_fit_vts(s, value) || s->set_aec_value(s, value);
    }
    // Shrinking: exposure first so it never exceeds the frame.
    return s->set_aec_value(s, value) || ov5640_fit_vts(s, value);
}

static int set_exposure_ctrl_long(sensor_t *s, int enable)
{
    int ret = s->set_exposure_ctrl(s, enable);
    if (ret == 0 && s->id.PID == OV5640_PID && s_default_vts > 0) {
        // Auto: back to the normal frame rate. Manual: re-fit the frame to
        // the stored manual exposure, if the host has set one.
        int exposure = enable ? 0 : s_manual_exposure;
        if (exposure + OV5640_VTS_MARGIN > s_default_vts) {
            ret = ov5640_fit_vts(s, exposure) || s->set_aec_value(s, exposure);
        } else {
            ret = ov5640_fit_vts(s, 0);
        }
    }
    return ret;
}

static cam_setting_t s_settings[] = {
    // image
    SETTING(brightness,     set_brightness,     -3, 3),
    SETTING(contrast,       set_contrast,       -3, 3),
    SETTING(saturation,     set_saturation,     -4, 4),
    SETTING(sharpness,      set_sharpness,      -3, 3),    // setting it turns auto-sharpness off
    SETTING(denoise,        set_denoise,         0, 8),    // 0 = auto
    SETTING(special_effect, set_special_effect,  0, 6),    // none, negative, grey, red, green, blue, sepia
    SETTING(quality,        set_quality,         0, 63),   // JPEG qscale, lower = better/bigger frames
    // white balance
    SETTING(awb,            set_whitebal,        0, 1),    // auto white balance
    SETTING(wb_mode,        set_wb_mode,         0, 4),    // auto, sunny, cloudy, office, home
    SETTING(awb_gain,       set_awb_gain,        0, 1),    // 1 = apply wb_mode's fixed gains
    // exposure
    SETTING_WRAP(aec,       set_exposure_ctrl,   0, 1, set_exposure_ctrl_long), // auto exposure
    SETTING(aec2,           set_aec2,            0, 1),    // night mode
    SETTING(ae_level,       set_ae_level,       -5, 5),    // auto exposure target
    SETTING_WRAP(aec_value, set_aec_value,       0, 2000, set_aec_value_long), // manual exposure in lines (aec 0); past VTS the frame is lengthened
    // gain
    SETTING(agc,            set_gain_ctrl,       0, 1),    // auto gain
    SETTING(agc_gain,       set_agc_gain,        0, 64),   // manual gain (agc 0)
    SETTING(gainceiling,    set_gainceiling,     0, 255),  // OV5640: raw ceiling, 16 = 1x; status is 8-bit
    // ISP blocks
    SETTING(bpc,            set_bpc,             0, 1),    // black pixel correction
    SETTING(wpc,            set_wpc,             0, 1),    // white pixel correction
    SETTING(raw_gma,        set_raw_gma,         0, 1),    // gamma
    SETTING(lenc,           set_lenc,            0, 1),    // lens shading correction
    SETTING(dcw,            set_dcw,             0, 1),    // OV5640: advanced AWB
    // orientation / test
    SETTING(hmirror,        set_hmirror,         0, 1),
    SETTING(vflip,          set_vflip,           0, 1),
    SETTING(colorbar,       set_colorbar,        0, 1),    // test pattern
};
#define NUM_SETTINGS (sizeof(s_settings) / sizeof(s_settings[0]))

// Held around camera (de)init and around every sensor access from the CDC
// task: esp_camera_deinit() frees the state that holds the sensor_t.
static SemaphoreHandle_t s_cam_lock;

static int setting_apply(sensor_t *s, const cam_setting_t *st)
{
    if (st->wrap) {
        return st->wrap(s, st->value);
    }
    sensor_setter_t set = *(sensor_setter_t *)((char *)s + st->setter_offset);
    return set ? set(s, st->value) : -1;
}

static int setting_read(const sensor_t *s, const cam_setting_t *st)
{
    const void *p = (const char *)&s->status + st->status_offset;
    switch (st->kind) {
    case ST_I8:  return *(const int8_t *)p;
    case ST_U8:  return *(const uint8_t *)p;
    case ST_U16: return *(const uint16_t *)p;
    }
    return 0;
}

// Called after the camera is (re)created, which resets the sensor registers.
// Caller holds s_cam_lock.
static void settings_reapply(sensor_t *s)
{
    for (size_t i = 0; i < NUM_SETTINGS; i++) {
        if (s_settings[i].value != SETTING_UNSET && setting_apply(s, &s_settings[i]) != 0) {
            ESP_LOGW(TAG, "re-applying %s=%d failed", s_settings[i].name, s_settings[i].value);
        }
    }
}

static esp_err_t camera_init(uint32_t xclk_freq_hz, pixformat_t pixel_format, framesize_t frame_size, int jpeg_quality, uint8_t fb_count)
{
    static bool inited = false;
    static uint32_t cur_xclk_freq_hz = 0;
    static pixformat_t cur_pixel_format = 0;
    static framesize_t cur_frame_size = 0;
    static int cur_jpeg_quality = 0;
    static uint8_t cur_fb_count = 0;

    if ((inited && cur_xclk_freq_hz == xclk_freq_hz && cur_pixel_format == pixel_format
            && cur_frame_size == frame_size && cur_fb_count == fb_count && cur_jpeg_quality == jpeg_quality)) {
        ESP_LOGD(TAG, "camera already inited");
        return ESP_OK;
    } else if (inited) {
        esp_camera_return_all();
        esp_camera_deinit();
        inited = false;
        ESP_LOGI(TAG, "camera RESTART");
    }

    camera_config_t camera_config = {
        .pin_pwdn = CAMERA_PIN_PWDN,
        .pin_reset = CAMERA_PIN_RESET,
        .pin_xclk = CAMERA_PIN_XCLK,
        .pin_sscb_sda = CAMERA_PIN_SIOD,
        .pin_sscb_scl = CAMERA_PIN_SIOC,

        .pin_d7 = CAMERA_PIN_D7,
        .pin_d6 = CAMERA_PIN_D6,
        .pin_d5 = CAMERA_PIN_D5,
        .pin_d4 = CAMERA_PIN_D4,
        .pin_d3 = CAMERA_PIN_D3,
        .pin_d2 = CAMERA_PIN_D2,
        .pin_d1 = CAMERA_PIN_D1,
        .pin_d0 = CAMERA_PIN_D0,
        .pin_vsync = CAMERA_PIN_VSYNC,
        .pin_href = CAMERA_PIN_HREF,
        .pin_pclk = CAMERA_PIN_PCLK,

        .xclk_freq_hz = xclk_freq_hz,
        .ledc_timer = LEDC_TIMER_0,
        .ledc_channel = LEDC_CHANNEL_0,

        .pixel_format = pixel_format,
        .frame_size = frame_size,

        .jpeg_quality = jpeg_quality,
        .fb_count = fb_count,
        .grab_mode = CAMERA_GRAB_WHEN_EMPTY,
        .fb_location = CAMERA_FB_IN_PSRAM
    };

    // initialize the camera sensor
    esp_err_t ret = esp_camera_init(&camera_config);
    if (ret != ESP_OK) {
        return ret;
    }

    // Get the sensor object, and then use some of its functions to adjust the parameters when taking a photo.
    // Note: Do not call functions that set resolution, set picture format and PLL clock,
    // If you need to reset the appeal parameters, please reinitialize the sensor.
    sensor_t *s = esp_camera_sensor_get();
    s->set_vflip(s, 1); // flip it back
    // initial sensors are flipped vertically and colors are a bit saturated
    if (s->id.PID == OV3660_PID) {
        s->set_brightness(s, 1); // up the blightness just a bit
        s->set_saturation(s, -2); // lower the saturation
    }

    if (s->id.PID == OV3660_PID || s->id.PID == OV2640_PID) {
        s->set_vflip(s, 1); // flip it back
    } else if (s->id.PID == GC0308_PID) {
        s->set_hmirror(s, 0);
    } else if (s->id.PID == GC032A_PID) {
        s->set_vflip(s, 1);
    }

    // Get the basic information of the sensor.
    camera_sensor_info_t *s_info = esp_camera_sensor_get_info(&(s->id));

    if (ESP_OK == ret && PIXFORMAT_JPEG == pixel_format && s_info->support_jpeg == true) {
        cur_xclk_freq_hz = xclk_freq_hz;
        cur_pixel_format = pixel_format;
        cur_frame_size = frame_size;
        cur_jpeg_quality = jpeg_quality;
        cur_fb_count = fb_count;
        inited = true;
        // set_framesize has just written this mode's frame length.
        s_default_vts = (s->id.PID == OV5640_PID) ? s->get_reg(s, OV5640_REG_VTS, 0xFFFF) : 0;
        settings_reapply(s);
    } else {
        ESP_LOGE(TAG, "JPEG format is not supported");
        return ESP_ERR_NOT_SUPPORTED;
    }

    return ret;
}

static void camera_stop_cb(void *cb_ctx)
{
    (void)cb_ctx;
    ESP_LOGI(TAG, "Camera Stop");
}

static esp_err_t camera_start_cb(uvc_format_t format, int width, int height, int rate, void *cb_ctx)
{
    (void)cb_ctx;
    ESP_LOGI(TAG, "Camera Start");
    ESP_LOGI(TAG, "Format: %d, width: %d, height: %d, rate: %d", format, width, height, rate);
    framesize_t frame_size = FRAMESIZE_QVGA;
    int jpeg_quality = 14;

    if (format != UVC_FORMAT_JPEG) {
        ESP_LOGE(TAG, "Only support MJPEG format");
        return ESP_ERR_NOT_SUPPORTED;
    }

    if (width == 320 && height == 240) {
        frame_size = FRAMESIZE_QVGA;
        jpeg_quality = 10;
    } else if (width == 480 && height == 320) {
        frame_size = FRAMESIZE_HVGA;
        jpeg_quality = 10;
    } else if (width == 640 && height == 480) {
        frame_size = FRAMESIZE_VGA;
        jpeg_quality = 12;
    } else if (width == 800 && height == 600) {
        frame_size = FRAMESIZE_SVGA;
        jpeg_quality = 14;
    } else if (width == 1280 && height == 720) {
        frame_size = FRAMESIZE_HD;
        jpeg_quality = 16;
    } else if (width == 1920 && height == 1080) {
        frame_size = FRAMESIZE_FHD;
        jpeg_quality = 16;
    } else {
        ESP_LOGE(TAG, "Unsupported frame size %dx%d", width, height);
        return ESP_ERR_NOT_SUPPORTED;
    }

    xSemaphoreTake(s_cam_lock, portMAX_DELAY);
    esp_err_t ret = camera_init(CAMERA_XCLK_FREQ, PIXFORMAT_JPEG, frame_size, jpeg_quality, CAMERA_FB_COUNT);
    xSemaphoreGive(s_cam_lock);
    if (ret != ESP_OK) {
        ESP_LOGE(TAG, "camera init failed");
        return ret;
    }

    return ESP_OK;
}

static uvc_fb_t* camera_fb_get_cb(void *cb_ctx)
{
    (void)cb_ctx;
    s_fb.cam_fb_p = esp_camera_fb_get();
    if (!s_fb.cam_fb_p) {
        return NULL;
    }
    s_fb.uvc_fb.buf = s_fb.cam_fb_p->buf;
    s_fb.uvc_fb.len = s_fb.cam_fb_p->len;
    s_fb.uvc_fb.width = s_fb.cam_fb_p->width;
    s_fb.uvc_fb.height = s_fb.cam_fb_p->height;
    s_fb.uvc_fb.format = s_fb.cam_fb_p->format;
    s_fb.uvc_fb.timestamp = s_fb.cam_fb_p->timestamp;

    if (s_fb.uvc_fb.len > UVC_MAX_FRAMESIZE_SIZE) {
        ESP_LOGE(TAG, "Frame size %d is larger than max frame size %d", s_fb.uvc_fb.len, UVC_MAX_FRAMESIZE_SIZE);
        esp_camera_fb_return(s_fb.cam_fb_p);
        return NULL;
    }
    return &s_fb.uvc_fb;
}

static void camera_fb_return_cb(uvc_fb_t *fb, void *cb_ctx)
{
    (void)cb_ctx;
    assert(fb == &s_fb.uvc_fb);
    esp_camera_fb_return(s_fb.cam_fb_p);
}

#if CONFIG_UVC_ENABLE_CDC
// CDC-ACM line protocol (LF or CRLF terminated, one reply line per command):
//   list                 -> list <name>:<min>:<max> ...   (all settings, one line)
//   get <name>           -> <name> <n>
//   set <name> <n>       -> <name> <n'>   (n' = clamped value actually applied)
//   anything else        -> err <reason>
// Empty lines are ignored.

#define CDC_TASK_STACK      4096
#define CDC_TASK_PRIORITY   3     // below the UVC tasks (4/5)

static TaskHandle_t s_cdc_task;

// Weak in TinyUSB; called from tud_task() context (a normal task, not an ISR).
void tud_cdc_rx_cb(uint8_t itf)
{
    (void)itf;
    TaskHandle_t task = s_cdc_task;
    if (task) {
        xTaskNotifyGive(task);
    }
}

// tud_cdc_write() takes only what fits in the (64-byte) TX FIFO, so keep
// flushing until the host has taken everything. Gives up after ~200 ms
// without progress (e.g. nobody has the port open).
static void cdc_write_all(const char *buf, size_t len)
{
    int idle_ms = 0;
    while (len > 0 && idle_ms < 200) {
        uint32_t n = tud_cdc_write(buf, len);
        tud_cdc_write_flush();
        if (n == 0) {
            vTaskDelay(pdMS_TO_TICKS(1));
            idle_ms++;
            continue;
        }
        buf += n;
        len -= n;
        idle_ms = 0;
    }
}

static void cdc_printf(const char *fmt, ...)
{
    char buf[80];
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(buf, sizeof(buf), fmt, ap);
    va_end(ap);
    if (n < 0) {
        return;
    }
    if ((size_t)n >= sizeof(buf)) {
        n = sizeof(buf) - 1;
        buf[n - 1] = '\n';   // keep the line terminated
    }
    cdc_write_all(buf, n);
}

// "list name:min:max name:min:max ...\n", one line, written piecewise.
static void cdc_handle_list(void)
{
    cdc_write_all("list", 4);
    for (size_t i = 0; i < NUM_SETTINGS; i++) {
        char item[48];
        int n = snprintf(item, sizeof(item), " %s:%d:%d",
                         s_settings[i].name, s_settings[i].min, s_settings[i].max);
        if (n > 0 && (size_t)n < sizeof(item)) {
            cdc_write_all(item, n);
        }
    }
    cdc_write_all("\n", 1);
}

static cam_setting_t *setting_find(const char *name)
{
    for (size_t i = 0; i < NUM_SETTINGS; i++) {
        if (strcmp(s_settings[i].name, name) == 0) {
            return &s_settings[i];
        }
    }
    return NULL;
}

// Whole string must be an optionally signed decimal integer. Values beyond
// the long range saturate (strtol); they get clamped to the setting's range.
static bool parse_int(const char *str, long *out)
{
    char *end;
    *out = strtol(str, &end, 10);
    return end != str && *end == '\0';
}

static void cdc_handle_get_set(bool is_set, cam_setting_t *st, long requested)
{
    xSemaphoreTake(s_cam_lock, portMAX_DELAY);
    sensor_t *s = esp_camera_sensor_get();   // NULL until a host starts streaming
    int rc = 0;
    if (is_set) {
        int old = st->value;
        st->value = requested < st->min ? st->min : requested > st->max ? st->max : (int)requested;
        if (s) {
            rc = setting_apply(s, st);
            if (rc != 0) {
                st->value = old;   // don't keep re-applying a failing value
            }
        }
    }
    int reply = s ? setting_read(s, st) : st->value;
    xSemaphoreGive(s_cam_lock);

    if (rc != 0) {
        cdc_printf("err sensor\n");
    } else if (reply == SETTING_UNSET) {
        cdc_printf("err no camera\n");
    } else {
        cdc_printf("%s %d\n", st->name, reply);
    }
}

static void cdc_handle_line(const char *line)
{
    char buf[64];
    strlcpy(buf, line, sizeof(buf));

    char *argv[3];
    int argc = 0;
    char *save;
    for (char *tok = strtok_r(buf, " \t", &save); tok; tok = strtok_r(NULL, " \t", &save)) {
        if (argc < 3) {
            argv[argc] = tok;
        }
        argc++;
    }

    if (argc == 0) {
        return;
    }
    if (strcmp(argv[0], "list") == 0 && argc == 1) {
        cdc_handle_list();
        return;
    }

    bool is_get = strcmp(argv[0], "get") == 0;
    bool is_set = strcmp(argv[0], "set") == 0;
    if (!is_get && !is_set) {
        cdc_printf("err unknown command\n");
        return;
    }
    if (argc != (is_set ? 3 : 2)) {
        cdc_printf("err usage: %s\n", is_set ? "set <name> <n>" : "get <name>");
        return;
    }
    cam_setting_t *st = setting_find(argv[1]);
    if (!st) {
        cdc_printf("err unknown setting\n");
        return;
    }
    long requested = 0;
    if (is_set && !parse_int(argv[2], &requested)) {
        cdc_printf("err bad value\n");
        return;
    }
    cdc_handle_get_set(is_set, st, requested);
}

static void cdc_task(void *arg)
{
    (void)arg;
    char line[64];
    size_t len = 0;
    bool discarding = false;   // line overflowed: drop until next '\n'

    for (;;) {
        // Wake on RX; the timeout is only a safety net for a missed notify.
        ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(100));

        uint8_t buf[32];
        uint32_t n;
        while ((n = tud_cdc_read(buf, sizeof(buf))) > 0) {
            for (uint32_t i = 0; i < n; i++) {
                char c = (char)buf[i];
                if (c == '\r') {
                    continue;
                }
                if (c == '\n') {
                    if (!discarding) {
                        line[len] = '\0';
                        cdc_handle_line(line);
                    }
                    len = 0;
                    discarding = false;
                } else if (discarding) {
                    // drop
                } else if (len >= sizeof(line) - 1) {
                    discarding = true;
                    len = 0;
                } else {
                    line[len++] = c;
                }
            }
        }
    }
}
#endif // CONFIG_UVC_ENABLE_CDC

void app_main(void)
{
    s_cam_lock = xSemaphoreCreateMutex();
    assert(s_cam_lock);

    uint8_t *uvc_buffer = (uint8_t *)malloc(UVC_MAX_FRAMESIZE_SIZE);
    if (uvc_buffer == NULL) {
        ESP_LOGE(TAG, "malloc frame buffer fail");
        return;
    }

    uvc_device_config_t config = {
        .uvc_buffer = uvc_buffer,
        .uvc_buffer_size = UVC_MAX_FRAMESIZE_SIZE,
        .start_cb = camera_start_cb,
        .fb_get_cb = camera_fb_get_cb,
        .fb_return_cb = camera_fb_return_cb,
        .stop_cb = camera_stop_cb,
    };

    ESP_LOGI(TAG, "Format List");
    ESP_LOGI(TAG, "\tFormat(1) = %s", "MJPEG");
    ESP_LOGI(TAG, "Frame List");
    // todo: more supported resolutions/rates than this? see camera_start_cb
    ESP_LOGI(TAG, "\tFrame(1) = %d * %d @%dfps", UVC_FRAMES_INFO[0][0].width, UVC_FRAMES_INFO[0][0].height, UVC_FRAMES_INFO[0][0].rate);
    ESP_LOGI(TAG, "\tFrame(2) = %d * %d @%dfps", UVC_FRAMES_INFO[0][1].width, UVC_FRAMES_INFO[0][1].height, UVC_FRAMES_INFO[0][1].rate);
    ESP_LOGI(TAG, "\tFrame(3) = %d * %d @%dfps", UVC_FRAMES_INFO[0][2].width, UVC_FRAMES_INFO[0][2].height, UVC_FRAMES_INFO[0][2].rate);
    ESP_LOGI(TAG, "\tFrame(3) = %d * %d @%dfps", UVC_FRAMES_INFO[0][3].width, UVC_FRAMES_INFO[0][3].height, UVC_FRAMES_INFO[0][3].rate);

    ESP_ERROR_CHECK(uvc_device_config(0, &config));
    ESP_ERROR_CHECK(uvc_device_init());

#if CONFIG_UVC_ENABLE_CDC
    // Created after uvc_device_init() so TinyUSB (and its CDC FIFOs) is up
    // before the first tud_cdc_read().
    if (xTaskCreate(cdc_task, "cdc_task", CDC_TASK_STACK, NULL,
                    CDC_TASK_PRIORITY, &s_cdc_task) != pdPASS) {
        ESP_LOGE(TAG, "failed to create cdc_task");
    }
#endif
}
