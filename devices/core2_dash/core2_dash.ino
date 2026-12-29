// Iris desk display: M5Stack Core2 v1.3 (2026-10-22).
//
// Polls GET /api/dash on the chat server every 30 s and paints it. Display
// only: the buttons change only this screen, and the payload carries no command.
// One set of big-type pages, day and night (owner 2026-10-29: "no need for the
// 2 modes"): time and temperature, the sky camera's newest frame (GET
// /api/dash?part=view, fetched only when the frame changes), the target's
// counts, FWHM median and last, and the sky as % of clear -- each only when
// there is data. No difference between imaging and other hours (owner
// 2026-10-29): outside imaging the server sends the last night's last target.
// The screen dims when the server says it is dark (sun below the horizon). The status page is the fallback: shown when the
// data is stale or missing, and in the rotation while the level is red.
// The colors are decided by the server (cmd_processing/dash.py): g fine,
// a look at it, r act now, x no data. If no good reply has arrived for
// STALE_MS the whole screen goes grey with the age, so an old "SHUT" is never
// read as current.
//
// Build: Arduino IDE or arduino-cli, board "M5Core2" (M5Stack board package),
// libraries M5Unified and ArduinoJson 7. Copy secrets.h.example to secrets.h.
// M5Unified, not the old M5Core2 library: v1.3 has the AXP2101 power chip.

#include <M5Unified.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <ArduinoJson.h>
#include "secrets.h"   // WIFI_SSID, WIFI_PASS, DASH_URL
#include <Update.h>
#include <Preferences.h>
#include "mbedtls/md.h"
#include "esp_ota_ops.h"
// Over-the-air update (2026-10-26). Both headers are written by
// scripts/core2_publish.py and gitignored; a build without them still runs,
// it just never updates itself.
#if __has_include("fw_version.h")
#include "fw_version.h"
#else
#define FW_VERSION "usb"
#endif
#if __has_include("ota_key.h")
#include "ota_key.h"
#define HAVE_OTA 1
#else
#define HAVE_OTA 0
#endif

static const uint32_t POLL_MS = 30000;
static const uint32_t STALE_MS = 180000;
// After dark the screen is dimmed (it is next to the bed; since 2026-10-29 by
// the sun, not by imaging); a red level brings the normal level back so an
// alert is still seen (2026-10-26).

// The three touch buttons (owner 2026-10-27). They only change what this
// screen shows; nothing is ever sent to the observatory.
//   tap:  A screen off (any button or a red level wakes it)
//         B the next view (owner 2026-12-29): observing data, the info page
//           (IP, Wi-Fi, firmware), the two flight pages, and round again.
//           Observing data is where a restart begins, and a red level
//           brings it back: the alert's words are on its status page.
//           The flight pages are in their own view only; observing data
//           no longer carries them, and no aircraft takes its screen.
//         C brightness low / medium / high, kept across restarts
//   hold: A previous page, B pause / resume rotation, C next page
static const uint8_t LEVEL_NORMAL[3]  = {40, 90, 160};
static const uint8_t LEVEL_DARK[3]    = {10, 25, 60};
static uint8_t brightLevel = 1;
static bool screenOff = false, paused = false;
static uint32_t pausedAt = 0;
// An accidental hold of B paused rotation all night on 2026-10-28; a pause now
// lasts at most PAUSE_MAX_MS and says so in plain words while it does.
static const uint32_t PAUSE_MAX_MS = 10UL * 60 * 1000;
enum View { VW_OBSERVE, VW_INFO, VW_AIR, VW_NVIEWS };
static uint8_t view = VW_OBSERVE;
static Preferences prefs;
// Portrait: 0 or 2. If the picture is upside down for the way the unit
// stands (USB-C at the bottom), switch to the other one.
static const uint8_t ROTATION = 2;

static JsonDocument doc;
static bool haveData = false;

// The FWHM is two pages, median then last, each "Ha 2.02" alone on its line so
// the digits are as large as the counts page's (owner 2026-10-28: too small).
// The FWHM chart, newest-frame and night-summary pages were dropped 2026-10-29.
// The dew page (2026-10-29): air minus dew point inside the observatory.
// The twilight page (2026-11-14): time to astronomical dawn while dark, to
// astronomical dusk otherwise, imaging or not. Every page 5 s (owner 2026-11-14).
// The cloud page (2026-11-15): the night's hours, the forecast cover the
// planner uses, a split mark where the models disagree.
// The seeing page (2026-11-25): the 850 hPa wind for the hour under way in
// the server's color, the advisor's label, and the night's worst hour.
// The aircraft page (2026-12-27): the aircraft passing over the roof, sent by
// the server only while nothing is imaging; shown in the flight view (button
// B) only since 2026-12-29. There a new aircraft brings its page up at once
// and stays in the rotation, 10 s a turn, while it is passing. After
// that the server keeps sending it marked "past": the same page, 5 s a turn,
// with "passed HH:MM" where the place to look was, until the next aircraft.
enum Page { PG_STATUS, PG_BIG_TIME, PG_BIG_TWI, PG_BIG_CLOUD, PG_BIG_SEEING, PG_BIG_VIEW, PG_BIG_COUNT, PG_BIG_FWHM, PG_BIG_LAST,
            PG_BIG_SKY, PG_BIG_DEW, PG_BIG_AIRS, PG_BIG_AIR, PG_NPAGES };
static const uint32_t PAGE_MS[PG_NPAGES] = {5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 5000, 10000};
static String airId = "";                      // the aircraft last shown: a new one takes the screen
static long serverSec = -1;                    // seconds since local midnight at the last good reply
static int page = PG_STATUS;
static uint32_t pageStart = 0;

static uint8_t* jpg = nullptr;                 // the sky camera's newest frame, in PSRAM
static size_t jpgLen = 0;
static const size_t JPG_MAX = 64 * 1024;
static String jpgId = "";
static uint32_t lastOk = 0, lastPoll = 0;

// Rain on an open roof (2026-12-17): the server sends "flash":"r" and the whole
// screen blinks red at full brightness, with no sound, over every page and
// over a screen that was switched off. Any button hushes it for FLASH_HUSH_MS;
// it comes back if it is still raining on an open roof after that. Stale data
// stops it: the status page's NO UPDATE line is the truth then.
static const uint32_t FLASH_HALF_MS = 500;
static const uint32_t FLASH_HUSH_MS = 10UL * 60 * 1000;
static uint32_t flashHushUntil = 0, flashAt = 0;
static bool flashing = false, flashPhase = false;

static bool flashWanted() {
  return haveData && millis() - lastOk <= STALE_MS
         && String(doc["flash"] | "") == "r" && millis() >= flashHushUntil;
}
static String lastErr = "starting";

// Wi-Fi on a mesh (2026-10-25): by default the ESP32 joins the FIRST access
// point that answers and never leaves it, so in the bedroom it held a distant
// node and stopped updating until carried outside. Connect to the strongest
// node, and rescan when the link is weak or two polls in a row fail -- at most
// every 2 minutes, so it cannot thrash.
static String failedFw = "";      // a version that failed its check: not tried again
static bool markedValid = false;
static int failsInRow = 0;
static uint32_t lastRejoin = 0;
static const int WEAK_RSSI = -78;               // dBm
static const uint32_t REJOIN_MS = 120000;

static void joinStrongest() {
  WiFi.disconnect();
  WiFi.setScanMethod(WIFI_ALL_CHANNEL_SCAN);
  WiFi.setSortMethod(WIFI_CONNECT_AP_BY_SIGNAL);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  lastRejoin = millis();
}

static void checkLink() {
  if (millis() - lastRejoin < REJOIN_MS) return;
  bool weak = WiFi.status() == WL_CONNECTED && WiFi.RSSI() < WEAK_RSSI;
  if (failsInRow >= 2 || weak || WiFi.status() != WL_CONNECTED) {
    joinStrongest();
    failsInRow = 0;
  }
}

static uint16_t colorFor(const char* c) {
  if (!c) return TFT_DARKGREY;
  switch (c[0]) {
    case 'g': return TFT_GREEN;
    case 'a': return TFT_ORANGE;
    case 'r': return TFT_RED;
    case 'w': return TFT_WHITE;
    default:  return TFT_DARKGREY;
  }
}

static void fetch() {
  if (WiFi.status() != WL_CONNECTED) { lastErr = "no wifi"; return; }
  HTTPClient http;
  http.setTimeout(15000);                      // first call after idle can take ~5 s
  // Say which build this is (core2 status shows it); '+' would read as a space.
  String fwq = String(FW_VERSION);
  fwq.replace("+", "%2B");
  if (!http.begin(String(DASH_URL) + "?fw=" + fwq)) { lastErr = "bad url"; return; }
  int code = http.GET();
  if (code == 200) {
    JsonDocument fresh;
    DeserializationError e = deserializeJson(fresh, http.getStream());
    if (!e && fresh["ok"].as<bool>()) {
      doc = fresh; haveData = true; lastOk = millis(); lastErr = ""; failsInRow = 0;
      serverSec = doc["sec"].isNull() ? -1 : (long)doc["sec"];
      if (!markedValid) { esp_ota_mark_app_valid_cancel_rollback(); markedValid = true; }
    } else {
      lastErr = e ? "bad json" : "server not ok"; failsInRow++;
    }
  } else {
    lastErr = "http " + String(code); failsInRow++;
  }
  http.end();
}


// Over-the-air update. The server advertises "fw": {"v", "size", "hmac"}.
// When v differs from this build, the image is streamed into the spare app
// slot while HMAC-SHA256 (key in ota_key.h) is computed over it, and the
// boot slot is switched ONLY if the HMAC matches -- so a corrupted or
// tampered download is discarded and this firmware keeps running.
static void otaScreen(const char* msg, int pct) {
  auto& d = M5.Display;
  d.startWrite();
  d.fillScreen(TFT_BLACK);
  d.fillRect(0, 0, 240, 30, TFT_DARKGREY);
  d.setTextColor(TFT_BLACK, TFT_DARKGREY);
  d.setTextSize(2); d.setCursor(8, 8); d.print("IRIS");
  d.setTextColor(TFT_WHITE, TFT_BLACK);
  d.setCursor(8, 120); d.print(msg);
  if (pct >= 0) {
    d.drawRect(8, 150, 224, 16, TFT_LIGHTGREY);
    d.fillRect(10, 152, 220 * pct / 100, 12, TFT_CYAN);
  }
  d.endWrite();
}

static void checkFirmware() {
#if HAVE_OTA
  if (!haveData || doc["fw"].isNull() || WiFi.status() != WL_CONNECTED) return;
  String v = doc["fw"]["v"] | "";
  String want = doc["fw"]["hmac"] | "";
  int size = doc["fw"]["size"] | 0;
  if (v.length() == 0 || v == FW_VERSION || v == failedFw) return;
  if (size <= 0 || want.length() != 64) return;
  HTTPClient http;
  http.setTimeout(20000);
  if (!http.begin(String(DASH_URL) + "?part=firmware")) return;
  if (http.GET() != 200 || http.getSize() != size) { http.end(); return; }
  if (!Update.begin(size)) { http.end(); failedFw = v; return; }
  otaScreen("updating", 0);
  mbedtls_md_context_t ctx;
  mbedtls_md_init(&ctx);
  mbedtls_md_setup(&ctx, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 1);
  mbedtls_md_hmac_starts(&ctx, OTA_KEY, sizeof(OTA_KEY));
  WiFiClient* st = http.getStreamPtr();
  static uint8_t buf[2048];
  size_t got = 0;
  int lastPct = -1;
  bool writeOk = true;
  uint32_t t0 = millis();
  while (got < (size_t)size && millis() - t0 < 180000) {
    size_t want_n = (size_t)size - got;
    if (want_n > sizeof(buf)) want_n = sizeof(buf);
    int n = st->readBytes(buf, want_n);
    if (n <= 0) { delay(5); continue; }
    mbedtls_md_hmac_update(&ctx, buf, n);
    if (Update.write(buf, n) != (size_t)n) { writeOk = false; break; }
    got += n;
    int pct = (int)(100.0 * got / size);
    if (pct / 5 != lastPct / 5) { otaScreen("updating", pct); lastPct = pct; }
  }
  uint8_t mac[32];
  mbedtls_md_hmac_finish(&ctx, mac);
  mbedtls_md_free(&ctx);
  http.end();
  char hex[65];
  for (int i = 0; i < 32; i++) snprintf(hex + 2 * i, 3, "%02x", mac[i]);
  if (writeOk && got == (size_t)size && want.equalsIgnoreCase(hex) && Update.end(true)) {
    otaScreen("restarting", 100);
    delay(800);
    ESP.restart();
  }
  Update.abort();
  failedFw = v;                                   // keep running this build
  otaScreen("update refused", -1);
  delay(3000);
#endif
}

// The sky camera's frame, only when it has changed since the last one.
static void fetchImage() {
  if (!haveData || doc["view"].isNull() || WiFi.status() != WL_CONNECTED) return;
  String id = doc["view"]["id"] | "";
  if (id == jpgId) return;
  if (!jpg) jpg = (uint8_t*)ps_malloc(JPG_MAX);
  if (!jpg) return;
  HTTPClient http;
  http.setTimeout(15000);
  if (!http.begin(String(DASH_URL) + "?part=view")) return;
  if (http.GET() == 200) {
    int len = http.getSize();
    if (len > 0 && (size_t)len <= JPG_MAX) {
      WiFiClient* st = http.getStreamPtr();
      size_t got = 0;
      uint32_t t0 = millis();
      while (got < (size_t)len && millis() - t0 < 10000) {
        int n = st->readBytes(jpg + got, len - got);
        if (n <= 0) delay(5); else got += n;
      }
      if (got == (size_t)len) { jpgLen = got; jpgId = id; }
    }
  }
  http.end();
}

// Portrait (2026-10-24): the Core2 stands on its side so the USB-C cable
// leaves from the bottom. 240 x 320, so each row is a small grey label with
// its value BELOW it, full width. The built-in font is 6 px wide per text
// size: a value of up to 13 characters is size 3, longer drops to size 2
// (20 characters) rather than running off the right edge.
static const int W = 240;

static void row(int y, const char* label, const String& value, uint16_t color) {
  auto& d = M5.Display;
  d.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
  d.setTextSize(1);
  d.setCursor(8, y);
  d.print(label);
  d.setTextColor(color, TFT_BLACK);
  bool big = value.length() * 18 <= W - 12;
  d.setTextSize(big ? 3 : 2);
  d.setCursor(8, big ? y + 11 : y + 14);
  d.print(value.substring(0, 20));
}

static void paintStatus() {
  auto& d = M5.Display;
  d.startWrite();
  d.fillScreen(TFT_BLACK);
  bool stale = !haveData || millis() - lastOk > STALE_MS;

  // Top band: overall level and the clock; the night state on the line below.
  uint16_t band = stale ? TFT_DARKGREY : colorFor(doc["level"]);
  d.fillRect(0, 0, W, 30, band);
  d.setTextColor(TFT_BLACK, band);
  d.setTextSize(2);
  d.setCursor(8, 8);
  d.print("IRIS");
  if (haveData) {
    d.setCursor(W - 12 * 5 - 8, 8);
    d.print(doc["t"].as<const char*>());
  }

  if (!haveData) {
    row(60, "STATUS", "NO DATA", TFT_DARKGREY);
    d.setTextSize(2); d.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
    d.setCursor(8, 110); d.print(lastErr);
    // What the router needs for a DHCP reservation, and what the chat's
    // allowlist will be given: shown until the first good reply.
    d.setTextSize(1);
    d.setCursor(8, 150); d.print("IP  "); d.print(WiFi.localIP().toString());
    d.setCursor(8, 166); d.print("MAC "); d.print(WiFi.macAddress());
    d.setCursor(8, 182); d.print("URL "); d.print(DASH_URL);
    d.setCursor(8, 198); d.printf("RSSI %d dBm", WiFi.status() == WL_CONNECTED ? (int)WiFi.RSSI() : 0);
    d.setCursor(8, 214); d.print("FW  "); d.print(FW_VERSION);
    d.endWrite();
    return;
  }

  auto grey = [&](uint16_t c) { return stale ? (uint16_t)TFT_DARKGREY : c; };

  d.setTextSize(2);
  d.setTextColor(grey(colorFor(doc["night"]["c"])), TFT_BLACK);
  d.setCursor(8, 38);
  d.print(doc["night"]["v"] | "");

  // Roof (north camera's newest read) with its age.
  String roof = doc["roof"]["v"] | "?";
  if (!doc["roof"]["age"].isNull()) {
    int age = doc["roof"]["age"];
    roof += age < 60 ? "  " + String(age) + "m" : "  " + String(age / 60) + "h";
  }
  row(64, "ROOF", roof, grey(colorFor(doc["roof"]["c"])));
  row(108, "SCOPE", doc["scope"]["v"] | "?", grey(colorFor(doc["scope"]["c"])));

  // Now imaging, or what comes next.
  if (!doc["now"].isNull()) {
    String now = String((const char*)doc["now"]["dso"]) + " " + (const char*)doc["now"]["filter"]
                 + " " + String((int)doc["now"]["n"]);
    if (!doc["now"]["of"].isNull()) now += "/" + String((int)doc["now"]["of"]);
    row(152, "NOW", now, grey(TFT_CYAN));
  } else if (!doc["next"].isNull()) {
    row(152, "NEXT", String((const char*)doc["next"]["dso"]) + " " + (const char*)doc["next"]["at"],
        grey(TFT_WHITE));
  } else {
    row(152, "NEXT", doc["tonight"]["image"] ? "-" : "no imaging", grey(TFT_WHITE));
  }

  // Roof window and disk, one per line.
  d.setTextSize(2);
  d.setTextColor(grey(TFT_LIGHTGREY), TFT_BLACK);
  const char* op = doc["tonight"]["opens"] | "--:--";
  const char* cl = doc["tonight"]["closes"] | "--:--";
  d.setCursor(8, 202); d.printf("open  %s", op);
  d.setCursor(8, 224); d.printf("close %s", cl);
  if (!doc["disk"].isNull()) {
    d.setTextColor(grey(colorFor(doc["disk"]["c"])), TFT_BLACK);
    d.setCursor(8, 246);
    d.printf("disk  %d GB", (int)doc["disk"]["gb"]);
  }
  // The sky camera: stars seen as a share of a clear sky (white under a moon,
  // which hides stars without any cloud).
  if (!doc["sky"].isNull()) {
    d.setTextColor(grey(colorFor(doc["sky"]["c"])), TFT_BLACK);
    d.setCursor(8, 268);
    d.printf("sky   %s%s", (const char*)(doc["sky"]["v"] | "?"), doc["sky"]["moon"] ? " moon" : "");
  }

  // Bottom: alerts, or how old the data is when it has gone stale.
  if (stale) {
    d.setTextColor(TFT_ORANGE, TFT_BLACK);
    d.setCursor(8, 282);
    d.printf("NO UPDATE %lus", (unsigned long)((millis() - lastOk) / 1000));
    d.setTextSize(1);
    d.setCursor(8, 304);
    d.printf("%s  wifi %d dBm", lastErr.c_str(), WiFi.status() == WL_CONNECTED ? (int)WiFi.RSSI() : 0);
  } else if (doc["alerts"].size() > 0) {
    d.setTextColor(colorFor(doc["level"]), TFT_BLACK);
    d.setCursor(8, 290);
    d.print(String(doc["alerts"][0].as<const char*>()).substring(0, 19));
  }
  d.endWrite();
}

static uint16_t filterColor(const char* f) {
  String s = f ? f : "";
  if (s == "L") return TFT_WHITE;
  if (s == "R" || s == "Ha") return TFT_RED;
  if (s == "G") return TFT_GREEN;
  if (s == "B") return 0x4C9F;                  // light blue
  if (s == "O-III") return TFT_CYAN;
  if (s == "S-II") return TFT_ORANGE;
  return TFT_LIGHTGREY;
}

// ---- big-type imaging pages ------------------------------------------------
// Text is scaled to fill its box (M5GFX scales any font), so the numbers are
// as large as the 240 x 320 screen allows.
static void fitText(const String& txt, int cx, int cy, int maxW, int maxH,
                    const lgfx::IFont* font, uint16_t color) {
  auto& d = M5.Display;
  d.setFont(font);
  d.setTextSize(1);
  float w = d.textWidth(txt), h = d.fontHeight();
  if (w < 1 || h < 1) return;
  float k = min((float)maxW / w, (float)maxH / h);
  d.setTextSize(k);
  d.setTextDatum(middle_center);
  d.setTextColor(color, TFT_BLACK);
  d.drawString(txt, cx, cy);
}

static void plainFont() {
  auto& d = M5.Display;
  d.setFont(&fonts::Font0);
  d.setTextSize(1);
  d.setTextDatum(top_left);
}

static String clockNow() {
  if (serverSec < 0) return String(doc["t"] | "--:--");
  long sec = (serverSec + (long)((millis() - lastOk) / 1000)) % 86400;
  char b[6];
  snprintf(b, sizeof(b), "%02ld:%02ld", sec / 3600, (sec / 60) % 60);
  return String(b);
}

// Page A: the time and the outside temperature, each half the screen.
static void paintBigTime() {
  auto& d = M5.Display;
  d.fillRect(0, 0, 240, 6, colorFor(doc["level"]));          // the level, as a thin bar
  fitText(clockNow(), 120, 85, 228, 140, &fonts::Font7, TFT_WHITE);
  String temp = doc["temp_f"].isNull() ? String("--") : String((int)round(doc["temp_f"].as<float>()));
  fitText(temp + "F", 120, 238, 228, 140, &fonts::FreeSansBold24pt7b, TFT_CYAN);
  plainFont();
}

// The next astronomical dawn or dusk: "DAWN in", the hours:minutes left
// (counted down here between polls from the server's seconds), and its clock time.
static String twiLeft() {
  long s = (long)(doc["tw"]["s"] | 0) - (long)((millis() - lastOk) / 1000);
  if (s <= 0) return String("now");
  long m = (s + 59) / 60;                        // round up: "0:01" until it is here
  char b[12];
  snprintf(b, sizeof(b), "%ld:%02ld", m / 60, m % 60);
  return String(b);
}

static void paintBigTwilight() {
  JsonObject t = doc["tw"];
  bool dawn = String((const char*)(t["k"] | "")) == "dawn";
  uint16_t c = dawn ? TFT_ORANGE : TFT_SKYBLUE;
  fitText(dawn ? "DAWN in" : "DUSK in", 120, 34, 228, 50, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  String left = twiLeft();                       // Font7 is digits and ':' only
  fitText(left, 120, 160, 228, 140, left == "now" ? (const lgfx::IFont*)&fonts::FreeSansBold24pt7b
                                                  : (const lgfx::IFont*)&fonts::Font7, c);
  fitText("at " + String((const char*)(t["at"] | "--:--")), 120, 282, 228, 56,
          &fonts::FreeSansBold24pt7b, c);
  plainFont();
}

// One row per dark hour: the hour, a bar as long as the cloud cover (green at
// or under the planner's limit, grey over it, darker over 70 %), the number,
// and a yellow "?" where the forecasts split. The limit is a yellow tick on
// every row; the hour under way is boxed.
static void paintBigCloud() {
  auto& d = M5.Display;
  JsonObject cl = doc["cl"];
  JsonArray hs = cl["h"];
  int lim = cl["lim"] | 40;
  String clear = String((const char*)(cl["clear"] | ""));
  fitText("CLOUDS", 120, 18, 228, 30, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  fitText(clear.length() ? "clear " + clear : String("no clear hours"), 120, 46, 228, 22,
          &fonts::FreeSansBold24pt7b, clear.length() ? TFT_GREEN : TFT_DARKGREY);
  int n = max(1, (int)hs.size());
  int top = 62, rowH = min(30, (320 - top) / n);
  const int barX = 34, barW = 150;
  d.setFont(&fonts::FreeSansBold12pt7b);
  d.setTextSize(rowH >= 24 ? 0.8f : 0.65f);
  int i = 0;
  for (JsonObject h : hs) {
    int y = top + rowH * i, c = h["c"] | 0;
    uint16_t col = c <= lim ? TFT_GREEN : (c > 70 ? TFT_DARKGREY : TFT_LIGHTGREY);
    char hb[4]; snprintf(hb, sizeof(hb), "%02d", (int)(h["h"] | 0));
    d.setTextDatum(middle_left);
    d.setTextColor(TFT_WHITE, TFT_BLACK);
    d.drawString(hb, 2, y + rowH / 2);
    d.fillRect(barX, y + 3, max(2, barW * c / 100), rowH - 6, col);
    d.drawFastVLine(barX + barW * lim / 100, y + 1, rowH - 2, TFT_YELLOW);
    d.setTextDatum(middle_right);
    d.setTextColor(col, TFT_BLACK);
    d.drawString(String(c), 222, y + rowH / 2);
    if (h["x"] | false) { d.setTextColor(TFT_YELLOW, TFT_BLACK); d.drawString("?", 238, y + rowH / 2); }
    if (h["now"] | false) d.drawRect(0, y, 240, rowH, TFT_WHITE);
    i++;
  }
  plainFont();
}

// The seeing wind: km/h at the level the site's FWHM follows (850 hPa), the
// hour under way, in the server's color (green good, amber fair, red poor or
// bad), its label, and the worst hour of the coming night.
static void paintBigSeeing() {
  JsonObject s = doc["se"];
  fitText("SEEING wind", 120, 30, 228, 40, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  fitText(String((int)(s["w"] | 0)), 120, 140, 228, 130, &fonts::Font7, colorFor(s["c"]));
  fitText("km/h  " + String((const char*)(s["s"] | "?")), 120, 238, 228, 44,
          &fonts::FreeSansBold24pt7b, colorFor(s["c"]));
  if (!s["mx"].isNull())
    fitText("tonight to " + String((int)s["mx"]), 120, 290, 228, 36, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  plainFont();
}

// Page B: the target, then one line per filter: "Ha: 12".
static void paintBigCount() {
  JsonObject im = doc["im"];
  JsonArray fs = im["filters"];
  int n = max(1, (int)fs.size());
  fitText(String((const char*)(im["dso"] | "?")), 120, 30, 228, 52, &fonts::FreeSansBold24pt7b, TFT_WHITE);
  int top = 64, rowH = min(64, (320 - top) / n);
  int i = 0;
  for (JsonObject f : fs) {
    String line = String((const char*)f["f"]) + ": " + String((int)f["n"]);
    fitText(line, 120, top + rowH * i + rowH / 2, 228, rowH - 6, &fonts::FreeSansBold24pt7b,
            filterColor(f["f"] | "?"));
    i++;
  }
  plainFont();
}

// Pages C and D: the same filters' FWHM, one value per line -- median on one
// page, the newest frame's on the next.
static void paintBigFwhm(bool last) {
  JsonObject im = doc["im"];
  JsonArray fs = im["filters"];
  int n = max(1, (int)fs.size());
  fitText(last ? "FWHM last" : "FWHM median", 120, 30, 228, 40, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  int top = 64, rowH = min(80, (320 - top) / n);
  int i = 0;
  for (JsonObject f : fs) {
    char b[24];
    snprintf(b, sizeof(b), "%s %.2f", (const char*)f["f"], (last ? f["last"] : f["med"]).as<float>());
    fitText(String(b), 120, top + rowH * i + rowH / 2, 228, rowH - 6, &fonts::FreeSansBold24pt7b,
            filterColor(f["f"] | "?"));
    i++;
  }
  plainFont();
}

// Page D: the sky camera's stars as a share of a clear sky, tonight's median
// and the newest reading (owner 2026-10-27). White under a bright moon, which
// lowers it without any cloud; otherwise green / amber / grey as on the status page.
static uint16_t skyColor(int pct, bool moon) {
  if (moon) return TFT_WHITE;
  return pct >= 65 ? TFT_GREEN : (pct < 20 ? TFT_DARKGREY : TFT_ORANGE);
}

static void paintBigSky() {
  JsonObject k = doc["im"]["sky"];
  bool moon = k["moon"] | false;
  fitText("SKY % clear", 120, 30, 228, 40, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  int med = k["med"] | 0, last = k["last"] | 0;
  fitText("med " + String(med) + "%", 120, 125, 228, 95, &fonts::FreeSansBold24pt7b, skyColor(med, moon));
  fitText("last " + String(last) + "%", 120, 230, 228, 95, &fonts::FreeSansBold24pt7b, skyColor(last, moon));
  if (moon) fitText("moon up", 120, 300, 160, 26, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  plainFont();
}

// The sky camera's newest frame, 240 x 240, with its time and the sky reading.
static void paintBigView() {
  fitText("SKY " + String((const char*)(doc["view"]["at"] | "")), 120, 20, 228, 34,
          &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  M5.Display.drawJpg(jpg, jpgLen, 0, 40, 240, 240);
  if (!doc["sky"].isNull()) {
    String v = String((const char*)(doc["sky"]["v"] | "?"));
    if (v.endsWith("%")) v += " clear";
    if (doc["sky"]["moon"] | false) v += " moon";
    fitText(v, 120, 300, 228, 34, &fonts::FreeSansBold24pt7b, colorFor(doc["sky"]["c"]));
  }
  plainFont();
}

// Inside the observatory: how far the air is above its dew point, in the
// server's color (green 3 C or more, amber 1-3 C, red under 1 C), then the
// humidity and the temperature it was worked out from.
static void paintBigDew() {
  JsonObject w = doc["dew"];
  fitText("DEW margin", 120, 30, 228, 40, &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  fitText(String((int)w["m"]) + "F", 120, 145, 228, 150, &fonts::FreeSansBold24pt7b, colorFor(w["c"]));
  fitText("RH " + String((int)w["rh"]) + "%  " + String((int)w["t"]) + "F", 120, 270, 228, 50,
          &fonts::FreeSansBold24pt7b, TFT_LIGHTGREY);
  plainFont();
}

// The aircraft passing over: callsign, who flies it, the type, the scheduled
// route when the server knows one, then height, heading and speed, and where
// to look. The server words every field; a red bar marks an emergency squawk.
static String thousands(long v) {
  char b[16];
  if (v >= 1000) snprintf(b, sizeof(b), "%ld,%03ld", v / 1000, v % 1000);
  else snprintf(b, sizeof(b), "%ld", v);
  return String(b);
}

// The tally before the aircraft page: how many passed over in the last hour
// and when the last one did. "min" under 60 means the server has not been
// watching a whole hour yet (a restart, or a run just ended), and says so.
static void paintBigAirs() {
  auto& d = M5.Display;
  JsonObject a = doc["airs"];
  const lgfx::IFont* f = &fonts::FreeSansBold24pt7b;
  d.fillRect(0, 0, 240, 6, TFT_SKYBLUE);
  int n = a["n"] | 0;
  int mins = a["min"] | 60;
  fitText("OVERHEAD", 120, 34, 228, 40, f, TFT_LIGHTGREY);
  fitText(String(n), 120, 130, 228, 130, f, n ? TFT_WHITE : TFT_DARKGREY);
  fitText(String(n == 1 ? "flight" : "flights") + (mins >= 60 ? " in the last hour" : " in " + String(mins) + " min"),
          120, 214, 228, 30, f, TFT_LIGHTGREY);
  if (!a["at"].isNull()) fitText("last " + String((const char*)a["at"]), 120, 276, 228, 52, f, TFT_CYAN);
  else fitText("none seen yet", 120, 276, 228, 30, f, TFT_DARKGREY);
  plainFont();
}
static void paintBigAir() {
  auto& d = M5.Display;
  JsonObject a = doc["air"];
  bool em = !a["em"].isNull();
  bool past = a["past"] | false;
  d.fillRect(0, 0, 240, 6, em ? TFT_RED : past ? TFT_DARKGREY : TFT_SKYBLUE);
  const lgfx::IFont* f = &fonts::FreeSansBold24pt7b;
  fitText(String((const char*)(a["cs"] | "?")), 120, 36, 228, 52, f, TFT_WHITE);
  String who = String((const char*)(a["who"] | ""));
  String ty = String((const char*)(a["ty"] | ""));
  if (who.length()) fitText(who, 120, 78, 228, 28, f, TFT_LIGHTGREY);
  if (ty.length()) fitText(ty, 120, who.length() ? 108 : 92, 228, 26, f, TFT_LIGHTGREY);
  if (!a["o"].isNull() && !a["d"].isNull()) {
    fitText(String((const char*)a["o"]) + " > " + String((const char*)a["d"]), 120, 148, 228, 40, f, TFT_CYAN);
    if (!a["oc"].isNull() && !a["dc"].isNull())
      fitText(String((const char*)a["oc"]) + " to " + String((const char*)a["dc"]), 120, 180, 228, 20, f, TFT_CYAN);
  } else if (em) {
    fitText("SQUAWK " + String((const char*)a["em"]), 120, 158, 228, 40, f, TFT_RED);
  }
  fitText(thousands((long)(a["alt"] | 0)) + " ft", 120, 222, 228, 46, f, TFT_GREEN);
  String go = "";
  if (!a["hd"].isNull()) go += String((const char*)a["hd"]);
  if (!a["kt"].isNull()) go += (go.length() ? "  " : "") + String((int)a["kt"]) + " kt";
  if (go.length()) fitText(go, 120, 262, 228, 28, f, TFT_LIGHTGREY);
  if (past) {
    fitText("passed " + String((const char*)(a["at"] | "--:--")), 120, 298, 228, 30, f, TFT_DARKGREY);
  } else {
    String look = String((int)(a["el"] | 0)) + " up " + String((const char*)(a["side"] | "?"))
                + "  " + String(a["km"].as<float>(), 1) + " km";
    fitText(look, 120, 298, 228, 30, f, TFT_YELLOW);
  }
  plainFont();
}

static bool dark() { return haveData && (doc["dark"] | false); }

// How long the page under way stays up: an aircraft that has passed gets an
// ordinary turn, one passing now a long one.
static uint32_t pageMs() {
  if (page == PG_BIG_AIR && haveData && (doc["air"]["past"] | false)) return 5000;
  return PAGE_MS[page];
}

static bool pageInView(int p) {
  bool air = (p == PG_BIG_AIRS || p == PG_BIG_AIR);
  return view == VW_AIR ? air : !air;
}

static bool pageHasData(int p) {
  if (!pageInView(p)) return false;
  bool im = haveData && !doc["im"].isNull();
  switch (p) {
    case PG_STATUS:    return haveData && String(doc["level"] | "g") == "r";   // alerts in words
    case PG_BIG_TIME:  return haveData;
    case PG_BIG_TWI:   return haveData && !doc["tw"].isNull();
    case PG_BIG_CLOUD: return haveData && doc["cl"]["h"].size() > 0;
    case PG_BIG_SEEING: return haveData && !doc["se"].isNull();
    case PG_BIG_VIEW:  return jpgLen > 0 && !doc["view"].isNull();
    case PG_BIG_COUNT:
    case PG_BIG_FWHM:
    case PG_BIG_LAST:  return im && doc["im"]["filters"].size() > 0;
    case PG_BIG_SKY:   return im && !doc["im"]["sky"].isNull();
    case PG_BIG_DEW:   return haveData && !doc["dew"].isNull();
    case PG_BIG_AIRS:  return haveData && !doc["airs"].isNull();
    case PG_BIG_AIR:   return haveData && !doc["air"].isNull();
  }
  return false;
}

// The flight view with nothing to show: the server asks the feed only while
// nothing is imaging, and a feed that does not answer is silence.
static void paintNoAir() {
  auto& d = M5.Display;
  const lgfx::IFont* f = &fonts::FreeSansBold24pt7b;
  bool im = haveData && !doc["im"].isNull();
  d.fillRect(0, 0, 240, 6, TFT_DARKGREY);
  fitText("OVERHEAD", 120, 34, 228, 40, f, TFT_LIGHTGREY);
  fitText("no flight data", 120, 140, 228, 40, f, TFT_DARKGREY);
  fitText(im ? "while imaging" : "the feed is silent", 120, 184, 228, 28, f, TFT_DARKGREY);
  plainFont();
}

// Button B's second view: who and where this display is.
static void paintInfo() {
  auto& d = M5.Display;
  d.startWrite();
  d.fillScreen(TFT_BLACK);
  plainFont();
  d.setTextColor(TFT_WHITE, TFT_BLACK);
  d.setTextSize(2);
  d.setCursor(8, 10);  d.print("INFO");
  d.setTextSize(1);
  d.setTextColor(TFT_LIGHTGREY, TFT_BLACK);
  int y = 44;
  auto line = [&](const String& a) { d.setCursor(8, y); d.print(a); y += 18; };
  line("FW   " + String(FW_VERSION));
  line("IP   " + WiFi.localIP().toString());
  line("WiFi " + String(WiFi.status() == WL_CONNECTED ? (int)WiFi.RSSI() : 0) + " dBm  " + WiFi.SSID());
  line("MAC  " + WiFi.macAddress());
  line("last reply " + String(haveData ? (millis() - lastOk) / 1000 : 0) + " s ago");
  line("brightness " + String(brightLevel == 0 ? "low" : brightLevel == 1 ? "medium" : "high"));
  line(String("rotation ") + (paused ? "paused" : "running"));
  y += 18;
  line("tap B: flights, then observing data");
  d.endWrite();
}

static int stepPage(int dir) {
  int p = page;
  for (int k = 0; k < PG_NPAGES; k++) {
    p = (p + dir + PG_NPAGES) % PG_NPAGES;
    if (pageHasData(p)) return p;
  }
  return page;
}

// Returns true when something on screen should change.
static bool handleButtons() {
  bool any = M5.BtnA.wasClicked() || M5.BtnB.wasClicked() || M5.BtnC.wasClicked()
             || M5.BtnA.wasHold() || M5.BtnB.wasHold() || M5.BtnC.wasHold();
  if (!any) return false;
  if (flashing) { flashHushUntil = millis() + FLASH_HUSH_MS; flashing = false; return true; }
  if (screenOff) { screenOff = false; return true; }           // any button wakes it
  if (M5.BtnA.wasClicked()) { screenOff = true; return true; }
  if (M5.BtnB.wasClicked()) {
    view = (view + 1) % VW_NVIEWS;
    if (view == VW_AIR) page = pageHasData(PG_BIG_AIRS) ? PG_BIG_AIRS : PG_BIG_AIR;
    else if (view == VW_OBSERVE) page = PG_BIG_TIME;
    pageStart = millis();
    return true;
  }
  if (M5.BtnC.wasClicked()) {
    brightLevel = (brightLevel + 1) % 3;
    prefs.putUChar("bright", brightLevel);
    return true;
  }
  if (view == VW_INFO && (M5.BtnA.wasHold() || M5.BtnC.wasHold())) view = VW_OBSERVE;   // a page step leaves the info page
  if (M5.BtnA.wasHold()) { page = stepPage(-1); pageStart = millis(); return true; }
  if (M5.BtnC.wasHold()) { page = stepPage(+1); pageStart = millis(); return true; }
  if (M5.BtnB.wasHold()) { paused = !paused; pausedAt = millis(); pageStart = millis(); return true; }
  return false;
}

// Stale data, or none yet, holds the status page: it is the one that says so.
static void paint() {
  bool stale = !haveData || millis() - lastOk > STALE_MS;
  bool red = haveData && String(doc["level"] | "g") == "r";
  if (red) { screenOff = false; view = VW_OBSERVE; }   // an alert always wakes the screen, on the pages that word it
  bool noAir = false;                            // the flight view with neither page to show
  if (stale) page = PG_STATUS;
  else if (!pageHasData(page)) {
    if (view != VW_AIR) page = PG_BIG_TIME;
    else if (pageHasData(PG_BIG_AIRS)) page = PG_BIG_AIRS;
    else if (pageHasData(PG_BIG_AIR)) page = PG_BIG_AIR;
    else noAir = true;
  }
  if (screenOff) { M5.Display.setBrightness(0); return; }
  M5.Display.setBrightness(dark() && !stale && !red ? LEVEL_DARK[brightLevel]
                                                    : LEVEL_NORMAL[brightLevel]);
  if (view == VW_INFO && !stale) { paintInfo(); return; }
  if (page == PG_STATUS) { paintStatus(); }
  else {
  M5.Display.startWrite();
  M5.Display.fillScreen(TFT_BLACK);
  if (noAir) paintNoAir();
  else if (page == PG_BIG_TIME) paintBigTime();
  else if (page == PG_BIG_TWI) paintBigTwilight();
  else if (page == PG_BIG_CLOUD) paintBigCloud();
  else if (page == PG_BIG_SEEING) paintBigSeeing();
  else if (page == PG_BIG_VIEW) paintBigView();
  else if (page == PG_BIG_DEW) paintBigDew();
  else if (page == PG_BIG_AIRS) paintBigAirs();
  else if (page == PG_BIG_AIR) paintBigAir();
  else if (page == PG_BIG_COUNT) paintBigCount();
  else if (page == PG_BIG_SKY) paintBigSky();
  else if (page == PG_BIG_LAST) paintBigFwhm(true);
  else paintBigFwhm(false);
  M5.Display.endWrite();
  }
  if (paused) {                                  // say so plainly, with the minutes left
    auto& d = M5.Display;
    int left = (int)((PAUSE_MAX_MS - min(PAUSE_MAX_MS, millis() - pausedAt)) / 60000) + 1;
    plainFont();
    d.fillRect(0, 300, 240, 20, TFT_YELLOW);
    d.setTextColor(TFT_BLACK, TFT_YELLOW);
    d.setTextSize(2);
    d.setCursor(6, 303);
    d.printf("PAUSED %dm  hold B", left);
  }
}

void setup() {
  auto cfg = M5.config();
  M5.begin(cfg);
  M5.Display.setRotation(ROTATION);
  prefs.begin("dash", false);
  brightLevel = prefs.getUChar("bright", 1) % 3;
  M5.Display.setBrightness(LEVEL_NORMAL[brightLevel]);
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  joinStrongest();
  paint();
}

void loop() {
  M5.update();                                 // power housekeeping and the touch buttons
  bool repaint = handleButtons();
  if (lastPoll == 0 || millis() - lastPoll >= POLL_MS) {
    lastPoll = millis();
    checkLink();
    fetch();
    checkFirmware();                           // before anything else uses the reply
    fetchImage();
    repaint = (page == PG_STATUS || view != VW_OBSERVE);   // other pages refresh on their next turn
    // In the flight view a new aircraft takes the screen at once (a pass lasts a few minutes).
    String id = (haveData && !doc["air"].isNull()) ? String((const char*)(doc["air"]["id"] | "")) : String("");
    bool passing = id.length() && !(doc["air"]["past"] | false);
    if (view == VW_AIR && passing && id != airId && !paused) { page = PG_BIG_AIR; pageStart = millis(); repaint = true; }
    airId = id;
  }
  if (flashWanted()) {                         // rain on an open roof: nothing else is shown
    if (!flashing || millis() - flashAt >= FLASH_HALF_MS) {
      flashing = true; flashAt = millis(); flashPhase = !flashPhase;
      M5.Display.setBrightness(255);
      M5.Display.fillScreen(flashPhase ? TFT_RED : TFT_BLACK);
    }
    delay(30);
    return;
  }
  if (flashing) { flashing = false; repaint = true; }   // it stopped: back to the pages
  if (paused && millis() - pausedAt >= PAUSE_MAX_MS) { paused = false; pageStart = 0; repaint = true; }
  static uint32_t lastPausedPaint = 0;           // keep the minutes-left label current
  if (paused && millis() - lastPausedPaint >= 60000) { lastPausedPaint = millis(); repaint = true; }
  if (!paused && millis() - pageStart >= pageMs()) {
    int next = page;
    for (int k = 0; k < PG_NPAGES; k++) {        // the next page that has something to show
      next = (next + 1) % PG_NPAGES;
      if (pageHasData(next)) break;
    }
    page = next;
    pageStart = millis();
    repaint = true;
  }
  // The big clock follows the minute between polls.
  static String shownClock = "";
  if (page == PG_BIG_TIME && clockNow() != shownClock) { shownClock = clockNow(); repaint = true; }
  if (repaint) paint();
  delay(30);                                   // short, so a tap is seen
}
