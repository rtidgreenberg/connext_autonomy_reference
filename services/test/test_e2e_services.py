#!/usr/bin/env python3
# (c) Copyright, Real-Time Innovations, 2026.  All rights reserved.
# RTI grants Licensee a license to use, modify, compile, and create derivative
# works of the software solely for use with RTI Connext DDS. Licensee may
# redistribute copies of the software provided that all such copies are subject
# to this license. The software is provided "as is", with no warranty of any
# type, including any warranty for fitness for any purpose. RTI is under no
# obligation to maintain or support the software. RTI shall not be liable for
# any incidental or consequential damages arising out of the use or inability
# to use the software.

"""
End-to-end tests for the services start scripts:

  - start_record.sh  — record DDS data to XCDR database
  - start_convert.sh — convert XCDR recording to CSV
  - start_replay.sh  — replay XCDR recording back onto DDS

Flow:
  1. Start Recording Service via start_record.sh (deploy config)
  2. Publish DDS samples on domain 1 (topics: Command)
  3. SIGTERM the recorder, verify XCDR database files exist
  4. Run start_convert.sh csv to produce CSV output
  5. Verify CSV files exist and contain expected data
  6. Create a fresh Command reader before starting Replay Service
  7. Verify the complete ordered sequence, from XCDR and converted JSON

Prerequisites:
  - $NDDSHOME set (rtirecordingservice, rtireplayservice, rticonverter)
  - Centralized QoS profiles at dds/qos/DDS_QOS_PROFILES.xml
  - Virtual environment with rti.connext == 7.7.0

Run standalone:
    cd services
    python3 test/test_e2e_services.py -v

Or as part of the suite (auto-skipped if prerequisites missing):
    python3 test/run_all_tests.py -v
"""

import csv
from contextlib import contextmanager
import glob
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest


RS_GUI_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rs_gui")
if RS_GUI_DIR not in sys.path:
    sys.path.insert(0, RS_GUI_DIR)

from app_core.connext_environment import detect_nddshome, ensure_rti_license

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SERVICES_DIR = os.path.dirname(SCRIPT_DIR)  # services/
REPO_ROOT = os.path.dirname(SERVICES_DIR)   # repo root

NDDSHOME = os.environ.get("NDDSHOME", "") or detect_nddshome()
RTI_LICENSE_FILE = os.environ.get("RTI_LICENSE_FILE", "") or ensure_rti_license(NDDSHOME)

RECORDER_BIN = os.path.join(NDDSHOME, "bin", "rtirecordingservice")
REPLAY_BIN = os.path.join(NDDSHOME, "bin", "rtireplayservice")
CONVERTER_BIN = os.path.join(NDDSHOME, "bin", "rticonverter")

START_RECORD_SH = os.path.join(SERVICES_DIR, "start_record.sh")
START_REPLAY_SH = os.path.join(SERVICES_DIR, "start_replay.sh")
START_CONVERT_SH = os.path.join(SERVICES_DIR, "start_convert.sh")

QOS_FILE = os.path.normpath(
    os.path.join(REPO_ROOT, "dds", "qos", "DDS_QOS_PROFILES.xml"))

# Test domain — matches the defaults in recording/replay config XML
TEST_DOMAIN_ID = 1

# Timing
RECORDER_STARTUP_SEC = 8
PUBLISHER_SAMPLES = 20
PUBLISHER_INTERVAL = 0.5
RECORDER_SETTLE_SEC = 3
CONVERTER_TIMEOUT_SEC = 30
REPLAY_TIMEOUT_SEC = 45
SHUTDOWN_WAIT_SEC = 10
DISCOVERY_WAIT_SEC = 10


def _skip_reason():
    """Return a skip reason string, or None if all prerequisites are met."""
    if not os.path.isfile(RECORDER_BIN):
        return f"rtirecordingservice not found: {RECORDER_BIN}"
    if not os.path.isfile(REPLAY_BIN):
        return f"rtireplayservice not found: {REPLAY_BIN}"
    if not os.path.isfile(CONVERTER_BIN):
        return f"rticonverter not found: {CONVERTER_BIN}"
    if not os.path.isfile(START_RECORD_SH):
        return f"start_record.sh not found: {START_RECORD_SH}"
    if not os.path.isfile(START_REPLAY_SH):
        return f"start_replay.sh not found: {START_REPLAY_SH}"
    if not os.path.isfile(START_CONVERT_SH):
        return f"start_convert.sh not found: {START_CONVERT_SH}"
    if not os.path.isfile(QOS_FILE):
        return f"QoS file not found: {QOS_FILE}"
    try:
        import rti.connextdds  # noqa: F401
    except ImportError:
        return "rti.connextdds not available"
    if not RTI_LICENSE_FILE or not os.path.isfile(RTI_LICENSE_FILE):
        return "RTI license file not available"
    return None


def _command_type():
    import rti.connextdds as dds

    cmd_type = dds.StructType("example_types::Command")
    cmd_type.add_member(dds.Member("command_id", dds.StringType(32),
                                   is_key=True))
    cmd_type.add_member(dds.Member("destination_id", dds.StringType(32)))
    cmd_type.add_member(dds.Member("command_type", dds.Int32Type()))
    cmd_type.add_member(dds.Member("message", dds.StringType(128)))
    cmd_type.add_member(dds.Member("urgent", dds.Uint16Type()))
    return cmd_type


def _publish_command_samples(domain_id, num_samples, interval):
    """Publish DynamicData samples on the 'Command' topic.

    Uses DynamicData so no IDL codegen dependency is needed.
    The 'deploy' recording config records topics matching
    'Button,Command,Position' — this publishes on 'Command'.

    Waits for at least one matched subscription (i.e. Recording Service's
    DataReader) before publishing to avoid the discovery race condition.
    """
    import rti.connextdds as dds

    ensure_rti_license(NDDSHOME)

    cmd_type = _command_type()

    qos = dds.DomainParticipantQos()
    participant = dds.DomainParticipant(domain_id, qos)
    topic = dds.DynamicData.Topic(participant, "Command", cmd_type)
    writer = dds.DynamicData.DataWriter(
        participant.implicit_publisher, topic)

    # Wait for Recording Service's DataReader to discover this writer
    print(f"[Services E2E] Waiting up to {DISCOVERY_WAIT_SEC}s for "
          f"subscriber discovery on domain {domain_id}...")
    deadline = time.time() + DISCOVERY_WAIT_SEC
    while time.time() < deadline:
        matched = writer.matched_subscriptions
        if len(matched) > 0:
            print(f"[Services E2E] Discovered {len(matched)} subscriber(s)")
            break
        time.sleep(0.5)
    else:
        print("[Services E2E] WARNING: No subscriber discovered, "
              "publishing anyway")

    print(f"[Services E2E] Publishing {num_samples} Command samples "
          f"on domain {domain_id}...")

    for i in range(num_samples):
        sample = dds.DynamicData(cmd_type)
        sample["command_id"] = f"cmd_{i:03d}"
        sample["destination_id"] = "test_dest"
        sample["command_type"] = i % 5  # cycles through enum values
        sample["message"] = f"E2E test command {i}"
        sample["urgent"] = i
        writer.write(sample)
        time.sleep(interval)

    print(f"[Services E2E] Published {num_samples} samples.")
    # Keep participant alive briefly so delivery completes
    time.sleep(2)
    participant.close()


@contextmanager
def _service(command, cwd, env):
    # The shell and RTI binary share this new group, not the test runner's.
    proc = subprocess.Popen(command, cwd=cwd, env=env, start_new_session=True)
    try:
        yield proc
    finally:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + SHUTDOWN_WAIT_SEC
            while time.monotonic() < deadline:
                proc.poll()  # Reap the launcher; its child may still be flushing.
                os.killpg(proc.pid, 0)
                time.sleep(0.1)
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # The group has exited.
        proc.wait(timeout=5)


@unittest.skipIf(_skip_reason(), _skip_reason() or "")
class TestE2EServices(unittest.TestCase):
    def test_record_convert_replay(self):
        with tempfile.TemporaryDirectory(prefix="connext-services-") as self.work_dir:
            self.xcdr_dir = os.path.join(self.work_dir, "log_dir", "xcdr")
            self.csv_dir = os.path.join(self.work_dir, "converted", "csv")
            self.env = os.environ.copy()
            self.env.update(NDDSHOME=NDDSHOME, RTI_LICENSE_FILE=RTI_LICENSE_FILE)
            self._record()
            self._verify_recording()
            self._convert("csv")
            self._verify_csv_output()
            self._replay()

    # ==================================================================
    # 1. Record
    # ==================================================================

    def _record(self):
        """start_record.sh launches Recording Service and records data."""
        with _service(["bash", START_RECORD_SH, "deploy"], self.work_dir, self.env) as proc:
            time.sleep(RECORDER_STARTUP_SEC)
            self.assertIsNone(proc.poll(), f"Recording Service exited (rc={proc.returncode})")
            _publish_command_samples(TEST_DOMAIN_ID, PUBLISHER_SAMPLES, PUBLISHER_INTERVAL)
            time.sleep(RECORDER_SETTLE_SEC)

    def _verify_recording(self):

        # Verify XCDR recording directory was created
        self.assertTrue(
            os.path.isdir(self.xcdr_dir),
            f"XCDR log directory not found: {self.xcdr_dir}")

        # Find .dat files (XCDR database files)
        dat_files = glob.glob(os.path.join(self.xcdr_dir, "*.dat"))
        self.assertGreater(
            len(dat_files), 0,
            f"No .dat files found in {self.xcdr_dir}")

        # Find metadata.db
        metadata_db = os.path.join(self.xcdr_dir, "metadata.db")
        self.assertTrue(
            os.path.isfile(metadata_db),
            f"metadata.db not found in {self.xcdr_dir}")

        print(f"[Services E2E] Recording verified: "
              f"{len(dat_files)} .dat file(s), metadata.db present")
        for f in dat_files:
            size = os.path.getsize(f)
            print(f"  {os.path.basename(f)}: {size} bytes")
            self.assertGreater(
                size, 0,
                f"Data file {os.path.basename(f)} is empty — "
                f"recorder did not capture any samples")

    # ==================================================================
    # 2. Convert to CSV
    # ==================================================================

    def _convert(self, output_format):
        os.makedirs(os.path.join(self.work_dir, "converted", output_format))
        with _service(["bash", START_CONVERT_SH, output_format], self.work_dir, self.env) as proc:
            self.assertEqual(proc.wait(timeout=CONVERTER_TIMEOUT_SEC), 0,
                             f"Conversion to {output_format} failed")

    def _verify_csv_output(self):
        """Verify CSV output files exist and contain expected data."""
        self.assertTrue(
            os.path.isdir(self.csv_dir),
            f"CSV output directory not found: {self.csv_dir}")

        # Find all CSV files (converter creates one per topic)
        csv_files = glob.glob(
            os.path.join(self.csv_dir, "**", "*.csv"), recursive=True)

        self.assertGreater(
            len(csv_files), 0,
            f"No CSV files found in {self.csv_dir}")

        print(f"[Services E2E] Found {len(csv_files)} CSV file(s):")

        found_command_csv = False
        for csv_path in csv_files:
            rel = os.path.relpath(csv_path, self.work_dir)
            size = os.path.getsize(csv_path)
            print(f"  {rel}: {size} bytes")

            # Read and validate the Command topic CSV
            basename = os.path.basename(csv_path).lower()
            if "command" in basename:
                found_command_csv = True
                self._validate_command_csv(csv_path)

        self.assertTrue(
            found_command_csv,
            f"No CSV file for Command topic found. "
            f"Files: {[os.path.basename(f) for f in csv_files]}")

    def _validate_command_csv(self, csv_path):
        """Validate the Command topic CSV file content."""
        with open(csv_path, newline="") as f:
            reader = csv.reader(f)
            rows = list(reader)

        # Must have header + data rows
        self.assertGreater(
            len(rows), 1,
            f"CSV has no data rows: {csv_path}")

        header = rows[0]
        data_rows = rows[1:]

        print(f"[Services E2E] Command CSV: {len(data_rows)} data row(s)")
        print(f"  Header: {header}")
        if data_rows:
            print(f"  First row: {data_rows[0]}")

        # Verify we got some samples (at least 1)
        self.assertGreaterEqual(
            len(data_rows), 1,
            f"Expected at least 1 Command sample, got {len(data_rows)}")

        # Verify header contains expected field names (case-insensitive)
        header_lower = [h.strip().lower() for h in header]
        # The CSV header may use the full qualified field name or just
        # the member name — check for a reasonable subset
        has_relevant_column = any(
            "command" in h or "message" in h or "urgent" in h
            for h in header_lower
        )
        self.assertTrue(
            has_relevant_column,
            f"CSV header missing expected columns. Header: {header}")

        print(f"[Services E2E] CSV validation passed for Command topic")

    # ==================================================================
    # 3. Replay
    # ==================================================================

    def _replay(self):
        """start_replay.sh replays recorded data back onto DDS."""
        self._verify_replay([], TEST_DOMAIN_ID, self.env)

        self._convert("json")
        env = self.env.copy()
        # Neither ignoring the explicit domain nor falling back to XCDR should pass.
        env["REPLAY_DOMAIN_ID"] = str(TEST_DOMAIN_ID + 1)
        env["REPLAY_XCDR_DATABASE_DIR"] = "unused-xcdr-directory"
        self._verify_replay(["json", str(TEST_DOMAIN_ID)], TEST_DOMAIN_ID, env)

    def _verify_replay(self, args, domain, env):
        import rti.connextdds as dds

        expected = [(f"cmd_{i:03d}", "test_dest", i % 5,
                     f"E2E test command {i}", i) for i in range(PUBLISHER_SAMPLES)]
        fields = ("command_id", "destination_id", "command_type", "message", "urgent")
        received = []
        with dds.DomainParticipant(domain) as participant:
            topic = dds.DynamicData.Topic(participant, "Command", _command_type())
            qos = dds.DataReaderQos()
            # Request retained samples in case discovery finishes after playback starts.
            qos.durability = dds.Durability.transient_local
            qos.reliability = dds.Reliability.reliable()
            reader = dds.DynamicData.DataReader(participant.implicit_subscriber, topic, qos)
            with _service(["bash", START_REPLAY_SH, *args], self.work_dir, env) as proc:
                deadline = time.monotonic() + REPLAY_TIMEOUT_SEC
                while True:
                    exited = proc.poll() is not None
                    for data in reader.take_data():
                        received.append(tuple(data[field] for field in fields))
                    if exited:
                        break
                    if time.monotonic() >= deadline:
                        self.fail(f"Replay on domain {domain} timed out after "
                                  f"{len(received)} of {len(expected)} commands")
                    time.sleep(0.05)
                self.assertEqual(proc.returncode, 0, f"Replay failed on domain {domain}")
                self.assertEqual(received, expected, f"Incorrect replay on domain {domain}")


# ===================================================================
# Main
# ===================================================================

if __name__ == "__main__":
    unittest.main(verbosity=2)
