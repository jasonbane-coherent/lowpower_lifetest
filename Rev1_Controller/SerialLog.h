#pragma once
#include <Arduino.h>

// The R4 WiFi core waits while UART bytes leave the board. Queue complete
// lines in RAM and transmit at most 16 bytes per control pass (~1.4 ms).
class SerialLog : public Print {
  static constexpr uint16_t capacity = 4096;
  uint8_t data[capacity];
  uint16_t head = 0, tail = 0, published = 0;
  bool discardLine = false;
public:
  uint32_t droppedLines = 0;

  size_t write(uint8_t byte) override {
    const uint16_t next = (head + 1) % capacity;
    if (next == tail) discardLine = true;
    if (!discardLine) {
      data[head] = byte;
      head = next;
    }
    if (byte == '\n') {
      if (discardLine) {
        ++droppedLines;
        head = published;
        discardLine = false;
      } else {
        published = head;
      }
    }
    return 1;
  }

  void transmit() {
    uint16_t bytes = published >= tail ? published - tail : capacity - tail;
    if (bytes == 0) return;
    if (bytes > 16) bytes = 16;
    const size_t sent = Serial.write(data + tail, bytes);
    // The R4 UART can return on TX_EMPTY before the final byte leaves the pin.
    // Wait for TX_COMPLETE before the next block reuses the transmitter.
    if (sent > 0) Serial.flush();
    tail = (tail + sent) % capacity;
  }
};
