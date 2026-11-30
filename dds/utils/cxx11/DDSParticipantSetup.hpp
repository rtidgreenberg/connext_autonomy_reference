/*
 * (c) Copyright, Real-Time Innovations, 2026.  All rights reserved.
 * RTI grants Licensee a license to use, modify, compile, and create derivative
 * works of the software solely for use with RTI Connext DDS. Licensee may
 * redistribute copies of the software provided that all such copies are subject
 * to this license. The software is provided "as is", with no warranty of any
 * type, including any warranty for fitness for any purpose. RTI is under no
 * obligation to maintain or support the software. RTI shall not be liable for
 * any incidental or consequential damages arising out of the use or inability
 * to use the software.
 */
#ifndef DDS_PARTICIPANT_SETUP
#define DDS_PARTICIPANT_SETUP

#include <iostream>
#include <csignal>
#include <string>
#include <mutex>
#include <unordered_map>
#include <thread>
#include <chrono>

#include <rti/rti.hpp>  // include all base plus extensions
#include <rti/core/cond/AsyncWaitSet.hpp>
#include <rti/distlogger/DistLogger.hpp>

// For example legibility.
using namespace rti::all;

/*
 * DDSParticipantSetup Class
 * 
 * The participant joins one DDS domain. Readers and writers share its XML
 * configuration and one AsyncWaitSet instead of creating a thread per endpoint.
 * Each endpoint attaches only the conditions it wants the wait set to dispatch.
 */
class DDSParticipantSetup {
private:
    const int _domain_id;
    std::string _qos_file_path;

    // Domain Participant
    DomainParticipant _participant = dds::core::null;

    // Async Waitset - centrally managed
    rti::core::cond::AsyncWaitSet _async_waitset = dds::core::null;

public:
    DDSParticipantSetup(
            const int domain_id,
            const int thread_pool_size = 5,
            const std::string &participant_qos_file = "",
            const std::string &participant_qos_profile = "",
            const std::string &app_name = "RTI_DDS_Application")
            : _domain_id(domain_id),
              _qos_file_path(participant_qos_file),
              _async_waitset(
                      AsyncWaitSetProperty().thread_pool_size(thread_pool_size))
    {
        // Without a named profile, use default participant QoS on the requested
        // domain. The XML path is still available for endpoint-specific QoS.
        if (participant_qos_profile.empty()) {
            _participant = dds::domain::DomainParticipant(_domain_id);
        } else {
            dds::core::QosProvider provider(participant_qos_file);
            auto qos = provider.participant_qos(participant_qos_profile);
            qos << rti::core::policy::EntityName().name(app_name);
            _participant = dds::domain::DomainParticipant(_domain_id, qos);
        }
    }

    DDSParticipantSetup(const DDSParticipantSetup&) = delete;
    DDSParticipantSetup& operator=(const DDSParticipantSetup&) = delete;

    // Endpoint handlers capture their wrapper. Wait for detachment to complete
    // before destroying it; never wait here from that condition's own handler.
    void detach_and_wait(dds::core::cond::Condition condition)
    {
        rti::core::cond::AsyncWaitSetCompletionToken done(_async_waitset);
        _async_waitset.detach_condition(condition, done);
        done.wait();
    }

    ~DDSParticipantSetup()
    {
        // Stop AsyncWaitSet before destruction
        try {
            _async_waitset.stop();
        } catch (const std::exception &e) {
            std::cerr << "Error stopping AsyncWaitSet during destruction: " 
                      << e.what() << std::endl;
        }

        std::cout << "DDSParticipantSetup destroyed" << std::endl;
    }

    // Getter for Domain Participant
    DomainParticipant &participant()
    {
        return _participant;
    }

    // Getter for AsyncWaitSet
    rti::core::cond::AsyncWaitSet &async_waitset()
    {
        return _async_waitset;
    }

    // Getter for QoS file path
    const std::string &qos_file_path() const
    {
        return _qos_file_path;
    }

};

#endif  // DDS_PARTICIPANT_SETUP