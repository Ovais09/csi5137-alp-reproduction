#include "decode_paths.hpp"

#include "alp/config.hpp"
#include "alp/constants.hpp"
#include "alp/decoder.hpp"
#include "alp/falp.hpp"
#include "fastlanes/unffor.hpp"

__attribute__((noinline)) void decode_fused(const EncodedVector& encoded, DecodeBuffers& buffers) {
    generated::falp::fallback::scalar::falp(encoded.packed.data(), buffers.values.data(),
        encoded.bit_width, &encoded.base, encoded.factor, encoded.exponent);
    alp::decoder<double>::patch_exceptions(buffers.values.data(), encoded.exceptions.data(),
        encoded.exception_positions.data(), &encoded.exception_count);
}

__attribute__((noinline)) void decode_non_fused(const EncodedVector& encoded, DecodeBuffers& buffers) {
    unffor::unffor(encoded.packed.data(), buffers.integers.data(), encoded.bit_width, &encoded.base);
    alp::decoder<double>::decode(buffers.integers.data(), encoded.factor, encoded.exponent,
        buffers.values.data());
    alp::decoder<double>::patch_exceptions(buffers.values.data(), encoded.exceptions.data(),
        encoded.exception_positions.data(), &encoded.exception_count);
}
