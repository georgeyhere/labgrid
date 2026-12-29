import shutil
import subprocess
import traceback

import pytest

from labgrid.driver import XSDBDriver
from labgrid.resource.remote import NetworkUSBDebugger
from labgrid.resource.udev import USBDebugger
from labgrid.strategy import StrategyError

# Stand-in for xsdb: a real Tcl interpreter with the xsdb commands replaced by ones that record how they were called.
# Boards show up as "targets" once LG_FAKE_POLLS target listings have been made.
FAKE_XSDB = r"""#!/usr/bin/env tclsh
set log [open $env(LG_FAKE_LOG) a]
proc record {args} { puts $::log $args; flush $::log }
set polls 0
set selected_cable ""
set target_cables {}
set stuck [expr {[info exists env(LG_FAKE_STUCK)] ? $env(LG_FAKE_STUCK) : ""}]
set unrecoverable [expr {[info exists env(LG_FAKE_UNRECOVERABLE)] ? $env(LG_FAKE_UNRECOVERABLE) : ""}]
set stuck_polls [expr {[info exists env(LG_FAKE_STUCK_POLLS)] ? $env(LG_FAKE_STUCK_POLLS) : 0}]
set recovery_polls [expr {[info exists env(LG_FAKE_RECOVERY_POLLS)] ? $env(LG_FAKE_RECOVERY_POLLS) : 0}]
set apu_polls 0
array set recovering {}
proc targets {args} {
    if {$args ne "-target-properties"} {
        record targets $args
        set tid [lindex $args 0]
        if {[dict exists $::target_cables $tid]} {
            set ::selected_cable [dict get $::target_cables $tid]
        }
        return
    }
    incr ::polls
    if {$::polls <= $::env(LG_FAKE_POLLS)} { return {} }
    incr ::apu_polls
    if {$::stuck_polls > 0 && $::apu_polls > $::stuck_polls} {
        set ::stuck {}
    }
    foreach serial [array names ::recovering] {
        if {$::recovering($serial) <= 0} {
            set idx [lsearch -exact $::stuck $serial]
            if {$idx >= 0} { set ::stuck [lreplace $::stuck $idx $idx] }
            unset ::recovering($serial)
        } else {
            incr ::recovering($serial) -1
        }
    }
    set result {}
    set ::target_cables {}
    set id 0
    foreach serial $::env(LG_FAKE_BOARDS) {
        if {$serial in $::stuck} {
            set names {{DAP (AHB AP transaction error, DAP status 0x30000021)} xc7z020}
        } else {
            set names {APU {ARM Cortex-A9 MPCore #0} {ARM Cortex-A9 MPCore #1} xc7z020}
        }
        foreach name $names {
            incr id
            dict set ::target_cables $id $serial
            lappend result [dict create target_id $id name $name jtag_cable_serial $serial]
        }
    }
    return $result
}
foreach cmd {fpga ps7_init ps7_post_config dow bpadd con} {
    proc $cmd {args} "record $cmd {*}\$args"
}
proc connect {args} {
    record connect {*}$args
    if {[info exists ::env(LG_FAKE_CONNECT_ERROR)]} {
        error $::env(LG_FAKE_CONNECT_ERROR)
    }
}
proc rst {args} {
    record rst {*}$args
    if {$args eq "-srst"} {
        if {[info exists ::env(LG_FAKE_RST_ERROR)]} {
            error $::env(LG_FAKE_RST_ERROR)
        }
        if {$::selected_cable ni $::unrecoverable} {
            if {$::recovery_polls > 0} {
                set ::recovering($::selected_cable) $::recovery_polls
            } else {
                set idx [lsearch -exact $::stuck $::selected_cable]
                if {$idx >= 0} {
                    set ::stuck [lreplace $::stuck $idx $idx]
                }
            }
        }
    }
}
rename source tcl_source
proc source {path} { record source $path }
if {[lindex $argv 0] eq "-interactive"} {
    record interactive
    set argv [lrange $argv 1 end]
}
if {[lindex $argv 0] ne "-eval" || [llength $argv] != 2} { error "unexpected arguments: $argv" }
if {[info exists env(LG_FAKE_BANNER)]} {
    puts $env(LG_FAKE_BANNER)
    flush stdout
}
if {[info exists env(LG_FAKE_PARTIAL_STDOUT)]} {
    puts -nonewline $env(LG_FAKE_PARTIAL_STDOUT)
}
eval [lindex $argv 1]
"""

BOARD = "210351A00001A"
OTHER_BOARD = "210351A00002A"


@pytest.fixture
def xsdb(tmp_path, monkeypatch):
    if not shutil.which("tclsh"):
        pytest.skip("tclsh not available")

    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = bindir / "xsdb"
    tool.write_text(FAKE_XSDB)
    tool.chmod(0o755)
    log = tmp_path / "xsdb.log"
    log.touch()
    monkeypatch.setenv("PATH", str(bindir), prepend=":")
    monkeypatch.setenv("LG_FAKE_LOG", str(log))
    monkeypatch.setenv("LG_FAKE_BOARDS", BOARD)
    monkeypatch.setenv("LG_FAKE_POLLS", "0")
    return lambda: log.read_text().splitlines()


@pytest.fixture
def files(tmp_path):
    paths = {}
    for name in ("design.bit", "ps7_init.tcl", "app.elf"):
        path = tmp_path / name
        path.touch()
        paths[name] = str(path)
    return paths


@pytest.fixture
def make_driver(target):
    def make(**kwargs):
        r = USBDebugger(target, name=None, match={"sys_name": "1-12"})
        r.avail = True
        d = XSDBDriver(target, name=None, **kwargs)
        target.activate(d)
        return d

    return make


def test_load_programs_bitstream(xsdb, files, make_driver):
    make_driver().load(files["design.bit"])

    assert xsdb() == ["connect", "targets 4", f"fpga -file {files['design.bit']}"]


def test_load_without_bitstream_raises(make_driver):
    with pytest.raises(ValueError, match="No bitstream"):
        make_driver().load()


def test_load_elf_runs_full_sequence(xsdb, files, make_driver):
    make_driver().load_elf(files["app.elf"], bitstream=files["design.bit"], ps7_init=files["ps7_init.tcl"])

    assert xsdb() == [
        "connect",
        "targets 1",
        "rst -system",
        "targets 4",
        f"fpga -file {files['design.bit']}",
        "targets 1",
        f"source {files['ps7_init.tcl']}",
        "ps7_init",
        "ps7_post_config",
        "targets 2",
        "rst -processor",
        f"dow {files['app.elf']}",
        "con",
    ]


def test_load_elf_stops_at_symbol(xsdb, files, make_driver):
    make_driver().load_elf(files["app.elf"], stop_at="main")

    assert xsdb()[-3:] == [f"dow {files['app.elf']}", "bpadd main", "con -block -timeout 10"]


def test_waits_for_board_to_appear(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_POLLS", "3")

    make_driver().load(files["design.bit"])

    assert "targets 4" in xsdb()


@pytest.mark.parametrize("serial", [BOARD, BOARD[:-1]], ids=["xsdb serial", "USB serial"])
def test_serial_selects_board(xsdb, files, make_driver, monkeypatch, serial):
    monkeypatch.setenv("LG_FAKE_BOARDS", f"{OTHER_BOARD} {BOARD}")

    make_driver(serial=serial).load(files["design.bit"])

    assert "targets 8" in xsdb()


def test_unknown_serial_fails_without_touching_boards(xsdb, files, make_driver):
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(serial="WRONG", timeout=1).load_elf(files["app.elf"])

    assert b"no board with JTAG cable serial WRONG found" in excinfo.value.output
    assert xsdb() == ["connect"]


def test_several_boards_need_a_serial(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_BOARDS", f"{OTHER_BOARD} {BOARD}")

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(timeout=2).load(files["design.bit"])

    assert b"several boards found" in excinfo.value.output
    assert xsdb() == ["connect"]


def test_paths_are_not_interpreted_as_tcl(xsdb, tmp_path, make_driver):
    path = tmp_path / "a b [exit 3] $x {.bit"
    path.touch()

    make_driver().load(str(path))

    assert str(path) in xsdb()[-1].replace("\\", "")


def test_debug_opens_interactive_session_stopped_at_main(xsdb, files, make_driver):
    make_driver().debug(files["app.elf"])

    calls = xsdb()
    assert calls[0] == "interactive"
    assert calls[-2:] == ["bpadd main", "con -block -timeout 10"]


def test_debug_rejects_remote_boards(target, files, mocker):
    mocker.patch("labgrid.resource.remote.RemotePlaceManager.poll")
    r = NetworkUSBDebugger(
        target, name=None, host="exporter", busnum=1, devnum=2, path="1-12", vendor_id=0x0403, model_id=0x6010
    )
    r.avail = True
    d = XSDBDriver(target, name=None)
    target.activate(d)

    with pytest.raises(NotImplementedError):
        d.debug(files["app.elf"])


def test_missing_file_fails_before_running_xsdb(xsdb, tmp_path, make_driver):
    with pytest.raises(FileNotFoundError):
        make_driver().load_elf(str(tmp_path / "missing.elf"))

    assert xsdb() == []


def test_load_elf_recovers_stuck_dap(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_STUCK", BOARD)

    make_driver(timeout=1).load_elf(files["app.elf"])

    assert xsdb() == [
        "connect",
        "targets 1",
        "rst -srst",
        "targets 1",
        "rst -system",
        "targets 2",
        "rst -processor",
        f"dow {files['app.elf']}",
        "con",
    ]


def test_debug_recovers_stuck_dap(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_STUCK", BOARD)

    make_driver(timeout=1).debug(files["app.elf"])

    calls = xsdb()
    assert calls[:5] == ["interactive", "connect", "targets 1", "rst -srst", "targets 1"]
    assert calls[-2:] == ["bpadd main", "con -block -timeout 1"]


def test_load_elf_fails_when_dap_reset_does_not_recover(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_STUCK", BOARD)
    monkeypatch.setenv("LG_FAKE_UNRECOVERABLE", BOARD)

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(timeout=1).load_elf(files["app.elf"])

    assert b"rst -srst" in excinfo.value.output
    assert b"power cycle" in excinfo.value.output
    assert xsdb() == ["connect", "targets 1", "rst -srst"]


def test_healthy_board_does_not_issue_srst(xsdb, files, make_driver):
    make_driver().load_elf(files["app.elf"])

    assert "rst -srst" not in xsdb()


def test_load_bitstream_ignores_stuck_dap(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_STUCK", BOARD)

    make_driver().load(files["design.bit"])

    assert xsdb() == ["connect", "targets 2", f"fpga -file {files['design.bit']}"]


def test_two_boards_only_resets_selected_stuck_board(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_BOARDS", f"{OTHER_BOARD} {BOARD}")
    monkeypatch.setenv("LG_FAKE_STUCK", f"{OTHER_BOARD} {BOARD}")

    make_driver(serial=BOARD, timeout=1).load_elf(files["app.elf"])

    assert xsdb() == [
        "connect",
        "targets 3",
        "rst -srst",
        "targets 3",
        "rst -system",
        "targets 4",
        "rst -processor",
        f"dow {files['app.elf']}",
        "con",
    ]


def test_two_boards_healthy_selected_ignores_other_stuck_board(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_BOARDS", f"{OTHER_BOARD} {BOARD}")
    monkeypatch.setenv("LG_FAKE_STUCK", OTHER_BOARD)

    make_driver(serial=BOARD, timeout=1).load_elf(files["app.elf"])

    calls = xsdb()
    assert "rst -srst" not in calls
    assert calls[:4] == ["connect", "targets 3", "rst -system", "targets 4"]


def test_load_elf_reports_failing_dap_reset(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_STUCK", BOARD)
    monkeypatch.setenv("LG_FAKE_RST_ERROR", "srst not supported for target")

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(serial=BOARD, timeout=1).load_elf(files["app.elf"])

    out = excinfo.value.output
    assert BOARD.encode() in out
    assert b"rst -srst on DAP failed" in out
    assert b"srst not supported for target" in out
    assert b"power cycle" in out
    assert xsdb() == ["connect", "targets 1", "rst -srst"]


def test_dap_first_then_apu_does_not_issue_srst(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_STUCK", BOARD)
    monkeypatch.setenv("LG_FAKE_STUCK_POLLS", "2")

    make_driver(serial=BOARD, timeout=2).load_elf(files["app.elf"])

    calls = xsdb()
    assert "rst -srst" not in calls
    assert calls[:4] == ["connect", "targets 1", "rst -system", "targets 2"]


def test_load_elf_restarts_deadline_after_dap_reset(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_STUCK", BOARD)
    monkeypatch.setenv("LG_FAKE_RECOVERY_POLLS", "1")

    make_driver(serial=BOARD, timeout=1).load_elf(files["app.elf"])

    assert xsdb() == [
        "connect",
        "targets 1",
        "rst -srst",
        "targets 1",
        "rst -system",
        "targets 2",
        "rst -processor",
        f"dow {files['app.elf']}",
        "con",
    ]


def test_xsdb_failure_message_shows_output_not_script(xsdb, files, make_driver):
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(serial="WRONG", timeout=1).load_elf(files["app.elf"])

    exc = excinfo.value
    msg = str(exc)
    assert exc.returncode == 1
    assert b"no board with JTAG cable serial WRONG found" in exc.output
    assert "no board with JTAG cable serial WRONG found" in msg
    assert "exit status 1" in msg
    assert "proc lg_cables" not in msg
    assert "lg_find_cable" not in msg
    assert "while executing" not in msg
    assert "proc lg_cables" not in str(exc.cmd)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True


def test_xsdb_failure_keeps_output_without_tcl_traceback(tmp_path, files, make_driver, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = bindir / "xsdb"
    tool.write_text("#!/bin/sh\necho 'custom xsdb error'\nexit 7\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir), prepend=":")

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver().load(files["design.bit"])

    exc = excinfo.value
    assert exc.returncode == 7
    assert b"custom xsdb error" in exc.output
    assert str(exc) == "xsdb failed (exit status 7): custom xsdb error"
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True


def test_debug_failure_hides_script(xsdb, files, make_driver):
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(serial="WRONG", timeout=1).debug(files["app.elf"])

    exc = excinfo.value
    assert exc.returncode == 1
    assert "exit status 1" in str(exc)
    assert "proc lg_cables" not in str(exc)
    assert "proc lg_cables" not in str(exc.cmd)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True


def test_xsdb_failure_strips_banner_before_marker(xsdb, files, make_driver, monkeypatch):
    banner = "\n".join(
        [
            "attempting to launch hw_server",
            "****** Xilinx hw_server v2026.2",
            "  **** Build date : Oct  1 2026",
            "    ** Copyright 1986-2026 AMD, Inc.",
            "INFO: hw_server application started",
            "INFO: Use Ctrl-C to exit hw_server application",
            "INFO: To connect to this hw_server instance use url: TCP:127.0.0.1:3121",
            "WARNING: GDB server is listening on all interfaces",
            "INFO: Done",
        ]
    )
    monkeypatch.setenv("LG_FAKE_BANNER", banner)

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(serial="NOSUCH", timeout=1).load_elf(files["app.elf"])

    exc = excinfo.value
    msg = str(exc)
    assert b"attempting to launch hw_server" in exc.output
    assert b"no board with JTAG cable serial NOSUCH found" in exc.output
    assert msg == "xsdb failed (exit status 1): no board with JTAG cable serial NOSUCH found"
    assert "hw_server" not in msg
    assert "while executing" not in msg


def test_xsdb_failure_without_marker_shows_tail(tmp_path, files, make_driver, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = bindir / "xsdb"
    lines = [f"line {i}" for i in range(1, 9)]
    tool.write_text("#!/bin/sh\n" + "".join(f"echo '{line}'\n" for line in lines) + "exit 7\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir), prepend=":")

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver().load(files["design.bit"])

    exc = excinfo.value
    assert exc.returncode == 7
    assert b"line 1" in exc.output
    assert b"line 8" in exc.output
    assert str(exc) == "xsdb failed (exit status 7): " + "\n".join(lines[-5:])


def test_xsdb_failure_preserves_multiline_message(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_BANNER", "attempting to launch hw_server")
    monkeypatch.setenv("LG_FAKE_CONNECT_ERROR", "first error line\nsecond error line\nthird error line")

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver().load_elf(files["app.elf"])

    exc = excinfo.value
    msg = str(exc)
    assert b"attempting to launch hw_server" in exc.output
    assert msg == "xsdb failed (exit status 1): first error line\nsecond error line\nthird error line"
    assert "hw_server" not in msg
    assert "while executing" not in msg


def test_xsdb_traceback_hides_script(xsdb, files, make_driver):
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver(serial="WRONG", timeout=1).load_elf(files["app.elf"])

    exc = excinfo.value
    tb = "".join(traceback.format_exception(exc))
    assert "proc lg_" not in tb
    assert "no board with JTAG cable serial WRONG found" in tb

    try:
        raise StrategyError("load failed") from exc
    except StrategyError as wrapped:
        wrapped_tb = "".join(traceback.format_exception(wrapped))
    assert "proc lg_" not in wrapped_tb
    assert "no board with JTAG cable serial WRONG found" in wrapped_tb


def test_xsdb_failure_flushes_partial_stdout_and_records_error_info(xsdb, files, make_driver, monkeypatch):
    monkeypatch.setenv("LG_FAKE_PARTIAL_STDOUT", "downloading 50%")
    monkeypatch.setenv("LG_FAKE_CONNECT_ERROR", "cable disconnected")

    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        make_driver().load_elf(files["app.elf"])

    exc = excinfo.value
    msg = str(exc)
    assert msg == "xsdb failed (exit status 1): cable disconnected"
    assert "downloading 50%" not in msg
    assert "while executing" not in msg
    assert b"downloading 50%" in exc.output
    assert b"while executing" in exc.output
    assert b"connect" in exc.output
    tb = "".join(traceback.format_exception(exc))
    assert "proc lg_" not in tb
    assert "while executing" not in tb
