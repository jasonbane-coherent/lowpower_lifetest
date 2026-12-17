#pragma once
#include <Arduino.h>

#ifndef ARDUINO_UNOWIFIR4
#error "Select Arduino UNO R4 WiFi."
#endif

// Configure the data latch and output direction together.
inline void outputLevel(int pin, bool high) {
  const uint32_t level = high ? IOPORT_CFG_PORT_OUTPUT_HIGH : IOPORT_CFG_PORT_OUTPUT_LOW;
  R_IOPORT_PinCfg(&g_ioport_ctrl, g_pin_cfg[pin].pin, IOPORT_CFG_PORT_DIRECTION_OUTPUT | level);
}

inline void safePins() {
  outputLevel(7, false);  // Control Enable
  outputLevel(9, false);  // Internal modulation
  outputLevel(6, true);   // Full fan command
}
