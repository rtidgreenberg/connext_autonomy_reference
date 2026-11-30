#include "application.hpp"
#include "DDSParameterSetup.hpp"
#include <future>

namespace {
using namespace std::chrono_literals;
const std::string qos = "dds/qos/DDS_QOS_PROFILES.xml";

void require(bool ok, const char* message)
{
    if (!ok) throw std::runtime_error(message);
}

void check_teardown(int domain)
{
    auto owner = std::make_shared<DDSParticipantSetup>(domain);
    require(owner->participant().domain_id() == domain, "default QoS changed the domain");
    bool rejected = false;
    try { DDSParticipantSetup invalid(domain, 1, qos, "Missing::Profile"); }
    catch (const dds::core::Exception&) { rejected = true; }
    require(rejected, "invalid profile silently fell back");

    using Reading = example_types::Position;
    auto reader = std::make_unique<DDSReaderSetup<Reading>>(owner, "UtilityTestPosition");
    auto writer = std::make_unique<DDSWriterSetup<Reading>>(owner, "UtilityTestPosition");
    owner.reset();
    std::promise<void> first_dispatch, entered, resume;
    auto gate = resume.get_future();
    reader->set_data_available_handler([&, count = 0](dds::sub::DataReader<Reading>& r) mutable {
        r.take();
        if (++count == 1) {
            first_dispatch.set_value();
            return;
        }
        entered.set_value();
        gate.wait();
    });
    const auto deadline = std::chrono::steady_clock::now() + 10s;
    while (!writer->writer().publication_matched_status().current_count()) {
        require(std::chrono::steady_clock::now() < deadline, "reader discovery timed out");
        std::this_thread::sleep_for(10ms);
    }
    writer->writer().write(Reading{});
    require(first_dispatch.get_future().wait_for(10s) == std::future_status::ready, "first callback did not run");
    writer->writer().write(Reading{});
    require(entered.get_future().wait_for(10s) == std::future_status::ready, "callback did not run");
    auto teardown = std::async(std::launch::async, [&] { reader.reset(); });
    bool blocked = teardown.wait_for(100ms) == std::future_status::timeout;
    resume.set_value();
    teardown.get();
    require(blocked, "reader destruction returned during its callback");
}

void check_replies(int domain)
{
    auto participant = [domain] {
        return std::make_shared<DDSParticipantSetup>(domain, 5, qos, qos_profiles::DEFAULT_PARTICIPANT);
    };
    auto s = participant(), a = participant(), b = participant();
    DDSServerParameterSetup server(s, "utility_test");
    server.set_parameters({DDSParameterUtils::make_parameter("alpha", 1),
                           DDSParameterUtils::make_parameter("beta", 2)});
    DDSClientParameterSetup first(a), second(b);
    // Warm up discovery without consuming either client's first get request.
    std::this_thread::sleep_for(2s);
    auto get = [](DDSClientParameterSetup& client, const std::string& name) {
        auto values = client.get_parameters("utility_test", {name});
        require(values.size() == 1 && std::string(values[0].name()) == name, "wrong parameter reply");
    };
    for (auto* peer : {&second, &first}) {
        auto other = std::async(std::launch::async, [&] { get(*peer, "beta"); });
        get(first, "alpha");
        other.get();
    }
    auto edits = std::async(std::launch::async, [&] {
        for (int i = 0; i < 10; ++i) {
            server.set_parameters({DDSParameterUtils::make_parameter("temporary", i)});
            server.delete_parameter("temporary");
        }
    });
    get(first, "alpha");
    require(!second.list_parameters("utility_test").empty(), "missing parameter names");
    edits.get();
}
}

int main(int argc, char** argv)
{
    if (argc != 2) return 2;
    try {
        const int domain = std::stoi(argv[1]);
        check_teardown(domain);
        check_replies(domain);
        std::cout << "PASS domain, callback teardown and correlated parameter replies\n";
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
