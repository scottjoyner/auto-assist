// MC-FLEET-003W: advisory arithmetic only; no execution authority.
#include <algorithm>
#include <array>
#include <charconv>
#include <cstdint>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <string>

using I = std::int64_t;
constexpr I limit = std::numeric_limits<I>::max();

I read_number() {
    std::string token;
    if (!(std::cin >> token) || token.size() > 19 ||
        (token.size() > 1 && token.front() == '0') ||
        token.front() < '0' || token.front() > '9')
        throw std::runtime_error("invalid integer");
    I value{};
    const auto parsed = std::from_chars(token.data(), token.data() + token.size(), value);
    if (parsed.ec != std::errc{} || parsed.ptr != token.data() + token.size())
        throw std::runtime_error("invalid integer");
    return value;
}

I add(I a, I b) {
    if (b > limit - a) throw std::runtime_error("aggregate overflow");
    return a + b;
}

template <std::size_t N> I total(const std::array<I, N>& values) {
    I result = 0;
    for (I value : values) result = add(result, value);
    return result;
}

I median_twice(std::array<I, 8> values) {
    std::sort(values.begin(), values.end());
    return add(values[3], values[4]);
}

int main() {
    try {
        std::array<I, 8> fresh{}, reuse{};
        std::array<I, 4> enrollment{}, retained{};
        for (auto& value : fresh) if (!(value = read_number())) throw std::runtime_error("zero duration");
        for (auto& value : reuse) if (!(value = read_number())) throw std::runtime_error("zero duration");
        for (auto& value : enrollment) value = read_number();
        for (auto& value : retained) if (!(value = read_number())) throw std::runtime_error("zero retained bytes");
        const I budget = read_number();
        std::string extra;
        if (std::cin >> extra) throw std::runtime_error("trailing token");
        const I f = total(fresh), r = total(reuse), e = total(enrollment), b = total(retained);
        const I lifecycle = add(r, e), fm = median_twice(fresh), rm = median_twice(reuse);
        int wins = 0;
        for (std::size_t i = 0; i < fresh.size(); ++i) wins += reuse[i] < fresh[i];
        std::cout << "{\"fresh_total_ns\":" << f << ",\"reuse_total_ns\":" << r
                  << ",\"enrollment_total_ns\":" << e << ",\"retained_bytes\":" << b
                  << ",\"fresh_median_twice_ns\":" << fm << ",\"reuse_median_twice_ns\":" << rm
                  << ",\"reuse_wins\":" << wins << ",\"reuse_with_enrollment_ns\":" << lifecycle
                  << ",\"gross_saving_ns\":" << f-r << ",\"lifecycle_saving_ns\":" << f-lifecycle
                  << ",\"retention_budget_met\":" << (b <= budget ? "true" : "false")
                  << ",\"selected_strategy\":null,\"execution_authorized\":false,\"promotion_authorized\":false,\"publication\":\"HOLD\"}\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 2;
    }
}
