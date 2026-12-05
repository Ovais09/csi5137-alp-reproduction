#include "decode_paths.hpp"

#include "alp/encoder.hpp"
#include "fastlanes/ffor.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <random>
#include <stdexcept>
#include <string>
#include <vector>

using Clock = std::chrono::steady_clock;
using Values = std::array<double, VECTOR_SIZE>;
using Integers = std::array<std::int64_t, VECTOR_SIZE>;
using Decoder = void (*)(const EncodedVector&, DecodeBuffers&);

struct Options {
    std::filesystem::path data_dir;
    std::filesystem::path output;
    std::filesystem::path manifest;
    std::uint64_t run_id = 1;
    std::uint64_t seed = 2026;
    unsigned trials = 7;
    unsigned sample_ms = 20;
    bool validate_only = false;
    bool self_test = false;
};

std::uint64_t bits(double value) {
    std::uint64_t result;
    std::memcpy(&result, &value, sizeof(result));
    return result;
}

double from_bits(std::uint64_t value) {
    double result;
    std::memcpy(&result, &value, sizeof(result));
    return result;
}

std::uint64_t checksum(const Values& values) {
    std::uint64_t result = UINT64_C(14695981039346656037);
    for (double value : values) {
        std::uint64_t word = bits(value);
        for (unsigned byte = 0; byte < 8; ++byte) {
            result ^= (word >> (8 * byte)) & 255;
            result *= UINT64_C(1099511628211);
        }
    }
    return result;
}

void verify(const Values& actual, const Values& expected) {
    for (std::size_t i = 0; i < VECTOR_SIZE; ++i) {
        if (bits(actual[i]) != bits(expected[i])) {
            throw std::runtime_error("Bitwise reconstruction failed at value " + std::to_string(i));
        }
    }
}

EncodedVector pack(const Integers& integers, unsigned expected_width, unsigned factor = 0,
                   unsigned exponent = 0) {
    EncodedVector result;
    result.factor = static_cast<std::uint8_t>(factor);
    result.exponent = static_cast<std::uint8_t>(exponent);
    alp::encoder<double>::analyze_ffor(integers.data(), result.bit_width, &result.base);
    if (result.bit_width != expected_width) {
        throw std::runtime_error("Expected width " + std::to_string(expected_width) +
            ", measured " + std::to_string(result.bit_width));
    }
    ffor::ffor(integers.data(), result.packed.data(), result.bit_width, &result.base);
    return result;
}

Values read_input(const std::filesystem::path& path, unsigned width) {
    std::ifstream stream(path);
    if (!stream) {
        throw std::runtime_error("Cannot open input " + path.filename().string());
    }
    Values values{};
    std::string token;
    std::size_t count = 0;
    while (stream >> token) {
        if (count == VECTOR_SIZE) {
            throw std::runtime_error("Input has more than 1024 values " + path.filename().string());
        }
        std::size_t consumed = 0;
        double value = std::stod(token, &consumed);
        if (consumed != token.size() || !std::isfinite(value) || std::trunc(value) != value ||
            value < 0 || value > std::ldexp(1.0, 52) - 1 || std::signbit(value)) {
            throw std::runtime_error("Expected finite nonnegative integral doubles in " + path.filename().string());
        }
        values[count++] = value;
    }
    if (count != VECTOR_SIZE) {
        throw std::runtime_error("Expected 1024 values in " + path.filename().string());
    }
    const auto bounds = std::minmax_element(values.begin(), values.end());
    if (*bounds.first != 0 || *bounds.second != std::ldexp(1.0, width) - 1) {
        throw std::runtime_error("Input endpoints do not match target width " + std::to_string(width));
    }
    return values;
}

void verify_paths(const EncodedVector& encoded, const Values& expected) {
    DecodeBuffers buffers;
    decode_fused(encoded, buffers);
    verify(buffers.values, expected);
    buffers.values.fill(std::numeric_limits<double>::quiet_NaN());
    decode_non_fused(encoded, buffers);
    verify(buffers.values, expected);
}

void self_test() {
    for (unsigned width : {0U, 1U, 7U, 16U, 31U, 32U, 51U, 52U}) {
        for (std::int64_t base : {INT64_C(123), INT64_C(-123)}) {
            Integers integers{};
            const auto max_offset = (UINT64_C(1) << width) - 1;
            for (std::size_t i = 0; i < VECTOR_SIZE; ++i) {
                integers[i] = base + static_cast<std::int64_t>((i * UINT64_C(2654435761)) & max_offset);
            }
            integers[0] = base;
            integers[1] = base + static_cast<std::int64_t>(max_offset);
            for (auto parameters : {std::pair<unsigned, unsigned>{0, 0}, {1, 3}}) {
                auto encoded = pack(integers, width, parameters.first, parameters.second);
                Values expected{};
                alp::decoder<double>::decode(integers.data(), encoded.factor, encoded.exponent, expected.data());
                verify_paths(encoded, expected);
            }
        }
    }
    Integers integers{};
    for (std::size_t i = 0; i < VECTOR_SIZE; ++i) {
        integers[i] = static_cast<std::int64_t>(i);
    }
    auto encoded = pack(integers, 10);
    Values expected{};
    alp::decoder<double>::decode(integers.data(), 0, 0, expected.data());
    const std::array<std::uint64_t, 4> special_bits{
        UINT64_C(0x8000000000000000), UINT64_C(0x7ff0000000000000),
        UINT64_C(0xfff0000000000000), UINT64_C(0x7ff8000000001234)};
    encoded.exception_count = special_bits.size();
    for (std::size_t i = 0; i < special_bits.size(); ++i) {
        const auto position = static_cast<std::uint16_t>(i * 300);
        encoded.exception_positions[i] = position;
        encoded.exceptions[i] = from_bits(special_bits[i]);
        expected[position] = encoded.exceptions[i];
    }
    verify_paths(encoded, expected);
    std::cout << "PASS decoder edge cases, signed bases, scaling, signed zero, infinities and NaN payload\n";
}

double elapsed_ns(Decoder decoder, const EncodedVector& encoded, DecodeBuffers& buffers,
                  std::uint64_t iterations) {
    const auto start = Clock::now();
    for (std::uint64_t i = 0; i < iterations; ++i) {
        decoder(encoded, buffers);
        // Make stores observable on each iteration, with identical overhead for both methods.
        asm volatile("" : : "g"(buffers.values.data()) : "memory");
    }
    return std::chrono::duration<double, std::nano>(Clock::now() - start).count();
}

std::uint64_t calibrate(Decoder decoder, const EncodedVector& encoded, DecodeBuffers& buffers,
                        double target_ns) {
    std::uint64_t iterations = 256;
    for (;;) {
        const double duration = elapsed_ns(decoder, encoded, buffers, iterations);
        if (duration >= target_ns) {
            return iterations;
        }
        if (iterations >= (UINT64_C(1) << 30)) {
            throw std::runtime_error("Cannot calibrate positive-duration samples");
        }
        iterations *= 2;
    }
}

std::uint64_t positive_integer(const std::string& text) {
    if (text.empty() || text.find_first_not_of("0123456789") != std::string::npos) {
        throw std::runtime_error("Expected a positive integer, received " + text);
    }
    const auto value = std::stoull(text);
    if (value == 0) {
        throw std::runtime_error("Expected a positive integer");
    }
    return value;
}

Options parse_options(int argc, char** argv) {
    Options options;
    for (int i = 1; i < argc; ++i) {
        const std::string argument = argv[i];
        if (argument == "--validate-only") { options.validate_only = true; continue; }
        if (argument == "--self-test") { options.self_test = true; continue; }
        if (argument == "--help") {
            std::cout << "alp_fusion_bench --data-dir DIR [--validate-only] [--output CSV --manifest CSV]\n"
                         "  --trials N --sample-ms N --run-id N --seed N; or --self-test\n";
            std::exit(0);
        }
        if (++i == argc) { throw std::runtime_error("Missing value for " + argument); }
        const std::string value = argv[i];
        if (argument == "--data-dir") { options.data_dir = value; }
        else if (argument == "--output") { options.output = value; }
        else if (argument == "--manifest") { options.manifest = value; }
        else if (argument == "--run-id") { options.run_id = positive_integer(value); }
        else if (argument == "--seed") { options.seed = positive_integer(value); }
        else if (argument == "--trials" || argument == "--sample-ms") {
            const auto number = positive_integer(value);
            if (number > 1000) { throw std::runtime_error(argument + " must be at most 1000"); }
            if (argument == "--trials") { options.trials = static_cast<unsigned>(number); }
            else { options.sample_ms = static_cast<unsigned>(number); }
        }
        else { throw std::runtime_error("Unknown option " + argument); }
    }
    if (!options.self_test && options.data_dir.empty()) {
        throw std::runtime_error("--data-dir is required");
    }
    if (!options.self_test && !options.validate_only && (options.output.empty() || options.manifest.empty())) {
        throw std::runtime_error("--output and --manifest are required for timing");
    }
    if (!options.output.empty() && !options.manifest.empty() &&
        std::filesystem::absolute(options.output).lexically_normal() ==
        std::filesystem::absolute(options.manifest).lexically_normal()) {
        throw std::runtime_error("Timing CSV and input manifest need different output paths");
    }
    return options;
}

int main(int argc, char** argv) {
    try {
        const auto options = parse_options(argc, argv);
        if (options.self_test) { self_test(); return 0; }
        std::vector<Values> inputs;
        std::vector<EncodedVector> encoded_vectors;
        for (unsigned width = 0; width <= 52; ++width) {
            auto values = read_input(options.data_dir / ("generated_doubles_bw" + std::to_string(width) + ".csv"), width);
            Integers integers{};
            // These original synthetic inputs are exact integers, with descriptor parameters (0, 0).
            std::transform(values.begin(), values.end(), integers.begin(),
                [](double value) { return static_cast<std::int64_t>(value); });
            auto encoded = pack(integers, width);
            verify_paths(encoded, values);
            inputs.push_back(values);
            encoded_vectors.push_back(encoded);
        }
        std::cerr << "PASS all 53 original inputs, 1024 values each, measured widths 0..52, exact reconstruction\n";
        if (options.validate_only) { return 0; }
        if (std::filesystem::exists(options.output) || std::filesystem::exists(options.manifest)) {
            throw std::runtime_error("Output already exists; choose new output paths");
        }
        std::ofstream output(options.output);
        std::ofstream manifest(options.manifest);
        output.exceptions(std::ios::badbit | std::ios::failbit);
        manifest.exceptions(std::ios::badbit | std::ios::failbit);
        output << "run_id,bit_width,method,trial,iterations,values_per_vector,elapsed_ns,ns_per_value,values_per_second,checksum,exception_count\n";
        manifest << "bit_width,actual_bit_width,values,factor,exponent,base,exception_count,checksum\n";
        output << std::setprecision(17);
        std::mt19937_64 random(options.seed);
        std::vector<unsigned> widths;
        for (unsigned width = 0; width <= 52; ++width) { widths.push_back(width); }
        std::shuffle(widths.begin(), widths.end(), random);
        const std::array<Decoder, 2> decoders{decode_fused, decode_non_fused};
        const std::array<const char*, 2> names{"fused", "non_fused"};
        for (const auto width : widths) {
            const auto& encoded = encoded_vectors[width];
            DecodeBuffers buffers;
            std::array<std::uint64_t, 2> iterations{};
            for (unsigned method = 0; method < 2; ++method) {
                for (unsigned i = 0; i < 2000; ++i) { decoders[method](encoded, buffers); }
                iterations[method] = calibrate(decoders[method], encoded, buffers, options.sample_ms * 1e6);
                verify(buffers.values, inputs[width]);
            }
            manifest << width << ',' << static_cast<unsigned>(encoded.bit_width) << ',' << VECTOR_SIZE
                << ",0,0," << encoded.base << ",0," << checksum(inputs[width]) << '\n';
            const unsigned first_method = static_cast<unsigned>(random() & 1);
            for (unsigned trial = 0; trial < options.trials; ++trial) {
                const unsigned first = (first_method + trial) % 2;
                for (unsigned order = 0; order < 2; ++order) {
                    const unsigned method = (first + order) % 2;
                    const double duration = elapsed_ns(decoders[method], encoded, buffers, iterations[method]);
                    verify(buffers.values, inputs[width]);
                    if (!std::isfinite(duration) || duration <= 0) { throw std::runtime_error("Invalid timer sample"); }
                    const double count = static_cast<double>(iterations[method]) * VECTOR_SIZE;
                    output << options.run_id << ',' << width << ',' << names[method] << ',' << trial << ','
                        << iterations[method] << ',' << VECTOR_SIZE << ',' << duration << ',' << duration / count
                        << ',' << count * 1e9 / duration << ',' << checksum(buffers.values) << ','
                        << encoded.exception_count << '\n';
                }
            }
        }
        output.flush();
        manifest.flush();
        std::cerr << "PASS timed outputs checked bitwise after every batch\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "ERROR " << error.what() << '\n';
        return 1;
    }
}
