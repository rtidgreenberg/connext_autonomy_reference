#!/bin/bash

# (c) Copyright, Real-Time Innovations, 2026.  All rights reserved.
# RTI grants Licensee a license to use, modify, compile, and create derivative
# works of the software solely for use with RTI Connext DDS. Licensee may
# redistribute copies of the software provided that all such copies are subject
# to this license. The software is provided "as is", with no warranty of any
# type, including any warranty for fitness for any purpose. RTI is under no
# obligation to maintain or support the software. RTI shall not be liable for
# any incidental or consequential damages arising out of the use or inability
# to use the software.



# Check NDDSHOME variable
if [[ -z "${NDDSHOME}" ]]; then
    echo "Must set the NDDSHOME environment variable "
    exit 1;
fi

if [[ -z "${RTI_LICENSE_FILE:-}" ]]; then
    for candidate in \
        "$NDDSHOME/rti_license.dat" \
        "$NDDSHOME/rti_license.txt" \
        "$HOME/.rti/rti_license.dat" \
        "$HOME/rti_license.dat"; do
        if [[ -f "$candidate" ]]; then
            export RTI_LICENSE_FILE="$candidate"
            break
        fi
    done
fi


# Replay Service configuration file
# QoS XML file — centralized profiles (available if replay config references them)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
xml="$REPO_ROOT/dds/qos/replay_service.xml"
qos_file="$REPO_ROOT/dds/qos/DDS_QOS_PROFILES.xml"

config=${1-xcdr}
if (( $# > 2 )) || [[ $config != xcdr && $config != json ]] ||
   [[ $# == 2 && ! $2 =~ ^[0-9]+$ ]]; then
    echo "Usage: $0 [xcdr|json [domain_id]]" >&2
    exit 2
fi
if (( $# == 2 )); then
    export REPLAY_DOMAIN_ID="$2"
fi

################################################################################
#                                 VERBOSITY                                    #
################################################################################

# Controls what type of messages are logged.
# <service_level> is the verbosity level for the service logs
# <dds_level> is the verbosity level for the DDS logs. 

# Both can take any of the following values:
# | SILENT      | No messages will be logged. (lowest verbosity) |
# | ERROR       | Log only high-priority error messages. (default) |
# | WARN        | Log warning and error messages. |
# | LOCAL       | Log verbose info, warnings, and errors about local Connext objects. |
# | REMOTE      | Log verbose info, warnings, and errors about remote objects. |

# Format:  <service_level>[:<dds_level>]
# Default: ERROR:ERROR

verbosity=ERROR:ERROR

################################################################################

echo "
---------------------------REPLAY SERVICE CONFIGS: -----------------------------
XML FILES used:  $xml
QoS FILE:        $qos_file
Logging Verbosity: $verbosity
CONFIG = $config

---------------------------REPLAY SERVICE CONFIGS: -----------------------------
"


# Run Replay Service
exec "$NDDSHOME/bin/rtireplayservice" -cfgName "$config" -verbosity "$verbosity" -cfgFile "$xml;$qos_file"
