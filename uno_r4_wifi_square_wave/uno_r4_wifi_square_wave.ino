// Arduino UNO R4 WiFi - Wi-Fi controlled square wave on D9
//
// HTTP examples:
//   GET /set?frequency=1000&duty=50
//   GET /status
//   GET /stop
//
// frequency is in Hz; duty is a percentage from 0 to 100.
// This first version uses micros()-scheduled GPIO transitions. It is intended
// for low-to-moderate frequencies where network control and easy bring-up are
// more important than sub-microsecond timing accuracy.

#include <WiFiS3.h>

const uint8_t WAVE_PIN = 9;
const uint32_t MIN_FREQUENCY_HZ = 1;
const uint32_t MAX_FREQUENCY_HZ = 10000;

char ssid[] = "YOUR_WIFI_SSID";
char pass[] = "YOUR_WIFI_PASSWORD";
WiFiServer server(80);
bool serverStarted = false;
uint32_t lastWiFiAttemptMs = 0;
const uint32_t WIFI_RETRY_INTERVAL_MS = 10000;

volatile uint32_t frequencyHz = 1000;
volatile uint8_t dutyPercent = 50;
volatile bool outputEnabled = true;

uint32_t highTimeUs = 500;
uint32_t lowTimeUs = 500;
bool outputState = false;
uint32_t nextTransitionUs = 0;

void recalculateTiming() {
  const uint32_t periodUs = 1000000UL / frequencyHz;
  highTimeUs = (periodUs * dutyPercent) / 100UL;
  lowTimeUs = periodUs - highTimeUs;

  // Avoid a zero-length phase in the scheduler. Duty-cycle endpoints are
  // handled as steady HIGH or LOW below.
  if (dutyPercent > 0 && highTimeUs == 0) highTimeUs = 1;
  if (dutyPercent < 100 && lowTimeUs == 0) lowTimeUs = 1;
}

void applyOutput() {
  if (!outputEnabled || dutyPercent == 0) {
    outputState = false;
    digitalWrite(WAVE_PIN, LOW);
    return;
  }
  if (dutyPercent == 100) {
    outputState = true;
    digitalWrite(WAVE_PIN, HIGH);
    return;
  }

  const uint32_t now = micros();
  if ((int32_t)(now - nextTransitionUs) >= 0) {
    outputState = !outputState;
    digitalWrite(WAVE_PIN, outputState ? HIGH : LOW);
    nextTransitionUs = now + (outputState ? highTimeUs : lowTimeUs);
  }
}

String urlDecode(String value) {
  value.replace("%20", " ");
  value.replace("%25", "%");
  return value;
}

String queryValue(const String &request, const String &key) {
  const String token = key + "=";
  int start = request.indexOf(token);
  if (start < 0) return "";
  start += token.length();
  int end = request.indexOf('&', start);
  if (end < 0) end = request.indexOf(' ', start);
  if (end < 0) end = request.length();
  return urlDecode(request.substring(start, end));
}

void sendResponse(WiFiClient &client, int code, const String &body) {
  client.print("HTTP/1.1 ");
  client.print(code == 200 ? "200 OK" : "400 Bad Request");
  client.print("\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n");
  client.print(body);
}

void printWiFiStatus() {
  Serial.print("Wi-Fi status code: ");
  Serial.println(WiFi.status());
  Serial.print("Local IP: ");
  Serial.println(WiFi.localIP());
  Serial.print("Signal strength (RSSI): ");
  Serial.println(WiFi.RSSI());
}

bool hasValidIp() {
  IPAddress ip = WiFi.localIP();
  return WiFi.status() == WL_CONNECTED &&
         !(ip[0] == 0 && ip[1] == 0 && ip[2] == 0 && ip[3] == 0);
}

void connectWiFi() {
  if (ssid[0] == '\0' || String(ssid) == "YOUR_WIFI_SSID") {
    Serial.println("ERROR: Set ssid[] in the sketch before uploading.");
    return;
  }

  Serial.print("Connecting to Wi-Fi network: ");
  Serial.println(ssid);
  Serial.println("The board must use a 2.4 GHz network.");

  WiFi.disconnect();
  delay(100);
  int result = WiFi.begin(ssid, pass);
  Serial.print("WiFi.begin() returned: ");
  Serial.println(result);

  const uint32_t startedMs = millis();
  while (millis() - startedMs < 20000) {
    if (WiFi.status() == WL_CONNECTED) {
      // DHCP can take a little longer than the association.
      for (uint8_t i = 0; i < 20 && !hasValidIp(); i++) {
        delay(250);
      }
      if (hasValidIp()) {
        Serial.println();
        Serial.println("========================================");
        Serial.println("CONNECTION STATUS: GOOD");
        Serial.println("Wi-Fi connected and DHCP assigned an IP.");
        printWiFiStatus();
        if (!serverStarted) {
          server.begin();
          serverStarted = true;
        }
        Serial.print("Wave control server: http://");
        Serial.println(WiFi.localIP());
        Serial.println("HTTP control is ready.");
        Serial.println("========================================");
        return;
      }
    }
    delay(500);
    Serial.print(".");
  }

  Serial.println();
  Serial.println("ERROR: Wi-Fi connection timed out after 20 seconds.");
  Serial.println("Check SSID, password, 2.4 GHz availability, and network security settings.");
  printWiFiStatus();
}

String statusJson() {
  String body = "{\"pin\":9,\"frequency_hz\":";
  body += frequencyHz;
  body += ",\"duty_percent\":";
  body += dutyPercent;
  body += ",\"enabled\":";
  body += outputEnabled ? "true" : "false";
  body += "}";
  return body;
}

void handleClient() {
  WiFiClient client = server.available();
  if (!client) return;

  String request;
  uint32_t startMs = millis();
  while (client.connected() && millis() - startMs < 250) {
    if (!client.available()) continue;
    char c = client.read();
    request += c;
    if (request.endsWith("\r\n\r\n")) break;
  }

  if (request.startsWith("GET /status")) {
    sendResponse(client, 200, statusJson());
  } else if (request.startsWith("GET /stop")) {
    outputEnabled = false;
    applyOutput();
    sendResponse(client, 200, statusJson());
  } else if (request.startsWith("GET /start")) {
    outputEnabled = true;
    nextTransitionUs = micros();
    sendResponse(client, 200, statusJson());
  } else if (request.startsWith("GET /set")) {
    String f = queryValue(request, "frequency");
    String d = queryValue(request, "duty");
    if (f.length() == 0 || d.length() == 0) {
      sendResponse(client, 400, "{\"error\":\"use /set?frequency=1000&duty=50\"}");
    } else {
      uint32_t newFrequency = constrain(f.toInt(), MIN_FREQUENCY_HZ, MAX_FREQUENCY_HZ);
      int newDuty = constrain(d.toInt(), 0, 100);
      frequencyHz = newFrequency;
      dutyPercent = (uint8_t)newDuty;
      recalculateTiming();
      nextTransitionUs = micros();
      sendResponse(client, 200, statusJson());
    }
  } else {
    sendResponse(client, 400, "{\"error\":\"unknown endpoint\"}");
  }
  delay(1);
  client.stop();
}

void setup() {
  pinMode(WAVE_PIN, OUTPUT);
  recalculateTiming();
  nextTransitionUs = micros();
  Serial.begin(115200);
  while (!Serial && millis() < 3000) {}

  connectWiFi();
}

void loop() {
  applyOutput();
  if (!hasValidIp()) {
    if (serverStarted) {
      Serial.println("Wi-Fi connection lost; stopping HTTP service until reconnected.");
      serverStarted = false;
    }
    if (millis() - lastWiFiAttemptMs >= WIFI_RETRY_INTERVAL_MS) {
      lastWiFiAttemptMs = millis();
      connectWiFi();
    }
  } else if (serverStarted) {
    handleClient();
  }
}
