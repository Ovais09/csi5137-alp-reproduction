#pragma once

#include <array>
#include <cstddef>
#include <cstdint>

constexpr std::size_t VECTOR_SIZE = 1024;

struct EncodedVector {
    alignas(64) std::array<std::int64_t, VECTOR_SIZE> packed{};
    alignas(64) std::array<double, VECTOR_SIZE> exceptions{};
    alignas(64) std::array<std::uint16_t, VECTOR_SIZE> exception_positions{};
    std::int64_t base = 0;
    std::uint16_t exception_count = 0;
    std::uint8_t bit_width = 0;
    std::uint8_t factor = 0;
    std::uint8_t exponent = 0;
};

struct DecodeBuffers {
    alignas(64) std::array<std::int64_t, VECTOR_SIZE> integers{};
    alignas(64) std::array<double, VECTOR_SIZE> values{};
};

// Both paths live in a separate translation unit and include identical exception patching.
void decode_fused(const EncodedVector& encoded, DecodeBuffers& buffers);
void decode_non_fused(const EncodedVector& encoded, DecodeBuffers& buffers);
