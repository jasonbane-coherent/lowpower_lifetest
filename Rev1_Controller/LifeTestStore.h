#pragma once
#include <Arduino.h>
#include <stddef.h>
#include <r_flash_lp.h>
struct PersistentRecordV1 {
  uint32_t magic;
  uint16_t formatVersion;
  uint16_t recordBytes;
  uint32_t sequence;
  uint32_t powerCyclingCycleCount;
  uint32_t steadyStateSeconds;
  uint32_t powerCyclingHeatSeconds;
  uint32_t powerCyclingCoolSeconds;
  uint32_t measurementModeSeconds;
  uint32_t crc32;
};
static_assert(sizeof(PersistentRecordV1) == 36 && offsetof(PersistentRecordV1, crc32) == 32,
              "Rev1 persistent record layout changed");

// Both sketches own this UNO's data flash exclusively. The board supplies its
// base address, erase unit and capacity. Erase the next block only after the
// current one contains a verified record (except on a completely fresh board).
class LifeTestStore {
  static constexpr uint32_t magic = 0x31523443;
  static constexpr int stride = 40;
  static constexpr int slotsPerBlock = FLASH_BLOCK_SIZE / stride;
  static constexpr int blocks = FLASH_TOTAL_SIZE / FLASH_BLOCK_SIZE;
  static_assert(blocks >= 2 && slotsPerBlock >= 1, "Insufficient flash for journal");
  flash_lp_instance_ctrl_t control{};
  flash_cfg_t config{};
  bool scanned = false;
  int block = -1;
  int slot = slotsPerBlock;

  static uint32_t crc(const PersistentRecordV1 &record) {
    const auto *bytes = reinterpret_cast<const uint8_t *>(&record);
    uint32_t value = ~0u;
    for (size_t i = 0; i < offsetof(PersistentRecordV1, crc32); ++i) {
      value ^= bytes[i];
      for (int bit = 0; bit < 8; ++bit) {
        value = (value >> 1) ^ ((value & 1) ? 0xEDB88320u : 0);
      }
    }
    return ~value;
  }

  static uint32_t address(int b, int j) {
    return FLASH_BASE_ADDRESS + b * FLASH_BLOCK_SIZE + j * stride;
  }

  bool prepareBlock(int next) {
    const uint32_t start = address(next, 0);
    flash_result_t result{};
    return R_FLASH_LP_Erase(&control, start, 1) == FSP_SUCCESS &&
           R_FLASH_LP_BlankCheck(&control, start, FLASH_BLOCK_SIZE, &result) == FSP_SUCCESS &&
           result == FLASH_RESULT_BLANK;
  }

public:
  bool load(PersistentRecordV1 &latest, bool &found) {
    found = false;
    config.irq = config.err_irq = FSP_INVALID_VECTOR;
    config.ipl = config.err_ipl = BSP_IRQ_DISABLED;
    config.data_flash_bgo = false;  // Finish each write before performing readback.
    if (R_FLASH_LP_Open(&control, &config) != FSP_SUCCESS) return false;
    for (int b = 0; b < blocks; ++b) {
      for (int j = 0; j < slotsPerBlock; ++j) {
        PersistentRecordV1 record;
        memcpy(&record, reinterpret_cast<const void *>(address(b, j)), sizeof(record));
        if (record.magic != magic || record.formatVersion != 1 ||
            record.recordBytes != sizeof(record) || crc(record) != record.crc32) continue;
        if (!found || int32_t(record.sequence - latest.sequence) > 0) {
          latest = record;
          block = b;
          found = true;
        }
      }
    }
    // After a restart, the next slot might contain a torn write.
    // Start in a different erase block and retain the last valid record.
    scanned = true;
    return true;
  }

  bool save(PersistentRecordV1 &totals) {
    if (!scanned) return false;
    int destination = block;
    if (slot == slotsPerBlock) {
      destination = (block + 1) % blocks;
      if (!prepareBlock(destination)) return false;
      slot = 0;
    }
    PersistentRecordV1 record = totals;
    ++record.sequence;
    record.magic = magic;
    record.formatVersion = 1;
    record.recordBytes = sizeof(record);
    record.crc32 = crc(record);

    const uint32_t start = address(destination, slot);
    const uint32_t payload = offsetof(PersistentRecordV1, crc32);
    const auto src = reinterpret_cast<uint32_t>(&record);
    if (R_FLASH_LP_Write(&control, src, start, payload) != FSP_SUCCESS ||
        R_FLASH_LP_Write(&control, src + payload, start + payload, sizeof(record.crc32)) != FSP_SUCCESS ||
        memcmp(reinterpret_cast<const void *>(start), &record, sizeof(record)) != 0) {
      slot = slotsPerBlock;
      return false;
    }
    totals = record;
    block = destination;
    ++slot;
    return true;
  }
};
