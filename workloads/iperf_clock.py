"""Record the native iperf3 test-start bounds while preserving its standard JSON output."""

import ctypes as ct
import json
import os
import sys
import time
from pathlib import Path


def run(role, marker, options):
    pointer = ct.c_void_p
    strings = ct.POINTER(ct.c_char_p)
    callback = ct.CFUNCTYPE(None, pointer)
    try:
        lib = ct.CDLL("libiperf.so.0")
        signatures = {
            "iperf_new_test": (pointer, []),
            "iperf_defaults": (ct.c_int, [pointer]),
            "iperf_parse_arguments": (ct.c_int, [pointer, ct.c_int, strings]),
            "iperf_set_on_new_stream_callback": (None, [pointer, callback]),
            "iperf_set_on_test_start_callback": (None, [pointer, callback]),
            "iperf_on_new_stream": (None, [pointer]),
            "iperf_on_test_start": (None, [pointer]),
            "iperf_run_server": (ct.c_int, [pointer]),
            "iperf_run_client": (ct.c_int, [pointer]),
            "iperf_free_test": (None, [pointer]),
            "iperf_strerror": (ct.c_char_p, [ct.c_int]),
        }
        for name, (result, arguments) in signatures.items():
            function = getattr(lib, name)
            function.restype, function.argtypes = result, arguments
        error_code = ct.c_int.in_dll(lib, "i_errno")
    except (AttributeError, OSError, ValueError):
        # A static or older installation can still produce its usual CLI reports.
        # Without callbacks the analysis retains the wider process-time bounds.
        os.execvp(options[0], options)

    marks = {}

    # Record the VM clock at each callback, then let libiperf perform its usual stream and test bookkeeping.
    @callback
    def stream_created(stream):
        marks["stream_created_ns"] = time.monotonic_ns()
        lib.iperf_on_new_stream(stream)

    @callback
    def test_started(test):
        marks["test_started_ns"] = time.monotonic_ns()
        lib.iperf_on_test_start(test)

    # In a single-stream trial, iperf3 sets the interval origin after creating
    # the data stream and immediately before invoking its test-start callback.
    args = (ct.c_char_p * (len(options) + 1))(*(os.fsencode(arg) for arg in options), None)
    test = lib.iperf_new_test()
    if not test:
        raise RuntimeError("libiperf could not allocate the test.")
    try:
        if lib.iperf_defaults(test) < 0 or lib.iperf_parse_arguments(test, len(options), args) < 0:
            raise RuntimeError(lib.iperf_strerror(error_code.value).decode())
        lib.iperf_set_on_new_stream_callback(test, stream_created)
        lib.iperf_set_on_test_start_callback(test, test_started)
        execute = lib.iperf_run_server if role == "server" else lib.iperf_run_client
        if execute(test) != 0:
            raise RuntimeError(lib.iperf_strerror(error_code.value).decode())
        with marker.open("x", encoding="utf-8") as output:
            json.dump(marks, output)
    finally:
        lib.iperf_free_test(test)


if __name__ == "__main__":
    try:
        run(sys.argv[1], Path(sys.argv[2]), sys.argv[3:])
    except (OSError, RuntimeError) as error:
        sys.exit(f"iperf3: {error}")
