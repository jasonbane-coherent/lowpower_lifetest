#pragma once
#include "Board.h"

enum Source { UNKNOWN_SOURCE, INTERNAL_SOURCE, EXTERNAL_SOURCE };
inline const char *sourceName(Source source) {
  if (source == INTERNAL_SOURCE) return "Internal";
  if (source == EXTERNAL_SOURCE) return "External";
  return "Center/unknown";
}

// For an open contact the board must establish LOW on the plain read and HIGH
// with the internal pull-up. A floating pin cannot establish this pattern.
struct Selector {
  Source stable = UNKNOWN_SOURCE, candidate = UNKNOWN_SOURCE;
  bool pulled = false, plainHigh = false, pulledHigh = false;
  uint8_t matchingPairs = 0;
  uint32_t switchedUs = 0, sinceMs = 0;

  void begin() {
    pinMode(1, INPUT);
    switchedUs = micros();
  }

  void update(bool mappingVerified = true) {
    const uint32_t ageUs = micros() - switchedUs;
    if (ageUs < 2000) return;
    const bool high = digitalRead(1) == HIGH;
    if ((stable == INTERNAL_SOURCE && !high) || (stable == EXTERNAL_SOURCE && high)) {
      stable = candidate = UNKNOWN_SOURCE;
      matchingPairs = 0;
    }
    if (ageUs > 20000 && stable == UNKNOWN_SOURCE) matchingPairs = 0;
    if (!pulled) {
      plainHigh = high;
    } else {
      pulledHigh = high;
      Source sample = UNKNOWN_SOURCE;
      if (mappingVerified && plainHigh == pulledHigh) {
        sample = high ? INTERNAL_SOURCE : EXTERNAL_SOURCE;
      }
      if (sample != candidate || matchingPairs == 0) {
        candidate = sample;
        sinceMs = millis();
        stable = UNKNOWN_SOURCE;
        matchingPairs = 0;
      }
      if (matchingPairs < 255) ++matchingPairs;
      if (matchingPairs >= 3 && uint32_t(millis() - sinceMs) >= 50) stable = candidate;
    }
    pulled = !pulled;
    pinMode(1, pulled ? INPUT_PULLUP : INPUT);
    switchedUs = micros();
  }
};
