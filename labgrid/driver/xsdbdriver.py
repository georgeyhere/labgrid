import re
import subprocess

import attr

from ..factory import target_factory
from ..protocol import BootstrapProtocol
from ..resource.common import NetworkResource
from ..step import step
from ..util.helper import processwrapper
from ..util.managedfile import ManagedFile
from .common import Driver

# xsdb's own "targets -filter" blocks for seconds if nothing matches, so targets are listed and compared here instead.
#
# lg_find_cable waits for the JTAG scan after "connect" and returns the serial of the only matching cable. Without a
# serial, it keeps looking for a moment so that a second board which shows up late is not missed.
# FTDI-based cables have a channel letter appended to their USB serial by xsdb, accept the serial with or without it.
SELECT_TCL = """
proc lg_cables {serial} {
    set cables {}
    foreach props [targets -target-properties] {
        if {![dict exists $props jtag_cable_serial]} { continue }
        set cable [dict get $props jtag_cable_serial]
        if {$serial eq "" || $cable eq $serial || [regexp {^(.*)[A-D]$} $cable -> usb] && $usb eq $serial} {
            lappend cables $cable
        }
    }
    return [lsort -unique $cables]
}
proc lg_find_cable {serial timeout} {
    set deadline [expr {[clock milliseconds] + $timeout * 1000}]
    while {[llength [set cables [lg_cables $serial]]] == 0} {
        if {[clock milliseconds] >= $deadline} {
            if {$serial eq ""} { error "no board found" }
            error "no board with JTAG cable serial $serial found"
        }
        after 250
    }
    if {$serial eq ""} {
        after 1000
        set cables [lg_cables $serial]
    }
    if {[llength $cables] != 1} { error "several boards found, set serial to one of: $cables" }
    return [lindex $cables 0]
}
proc lg_find_target {targets_list cable pattern} {
    foreach props $targets_list {
        if {[dict exists $props jtag_cable_serial] && [dict get $props jtag_cable_serial] eq $cable
            && [string match $pattern [dict get $props name]]} {
            return [dict get $props target_id]
        }
    }
    return ""
}
proc lg_select {cable pattern timeout} {
    set deadline [expr {[clock milliseconds] + $timeout * 1000}]
    while 1 {
        set id [lg_find_target [targets -target-properties] $cable $pattern]
        if {$id ne ""} {
            targets $id
            return
        }
        if {[clock milliseconds] >= $deadline} { error "no target matching $pattern found on JTAG cable $cable" }
        after 250
    }
}
proc lg_select_apu {cable timeout} {
    set now [clock milliseconds]
    set deadline [expr {$now + $timeout * 1000}]
    set reset_after [expr {$now + min(1000, $timeout * 1000)}]
    set reset_tried 0
    while 1 {
        set targets_list [targets -target-properties]
        set id [lg_find_target $targets_list $cable APU]
        if {$id ne ""} {
            targets $id
            return
        }
        set now [clock milliseconds]
        if {!$reset_tried && $now >= $reset_after} {
            set dap [lg_find_target $targets_list $cable DAP*]
            if {$dap ne ""} {
                if {[catch {
                    targets $dap
                    rst -srst
                } err]} {
                    error "no target matching APU found on JTAG cable $cable; rst -srst on DAP failed ($err); a power cycle may be needed"
                }
                set reset_tried 1
                set deadline [expr {[clock milliseconds] + $timeout * 1000}]
                after 250
                continue
            }
        }
        if {$now >= $deadline} {
            if {$reset_tried} {
                error "no target matching APU found on JTAG cable $cable after rst -srst on DAP; a power cycle may be needed"
            }
            error "no target matching APU found on JTAG cable $cable"
        }
        after 250
    }
}
"""


def _tcl_quote(value):
    """Escape value so that Tcl reads it as a single literal word"""
    return re.sub(r"([^\w./-])", r"\\\1", value)


_ERROR_MARKER = "LG_XSDB_ERROR"
_FALLBACK_LINES = 5


def _format_xsdb_output(output):
    """Extract xsdb's error message from captured PTY output.

    When _script() marks errors, return everything after the marker line.
    Otherwise (e.g. xsdb crashed or failed to start), return the last few non-empty lines.
    """
    if not output:
        return ""
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line]
    if not lines:
        return ""
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == _ERROR_MARKER:
            after = lines[i + 1 :]
            if after:
                return "\n".join(after)
            break
    return "\n".join(lines[-_FALLBACK_LINES:])


class _XSDBError(subprocess.CalledProcessError):
    """CalledProcessError whose message shows xsdb's output instead of the generated Tcl script."""

    def __str__(self):
        detail = _format_xsdb_output(self.output)
        if detail:
            return f"xsdb failed (exit status {self.returncode}): {detail}"
        return f"xsdb failed (exit status {self.returncode})"


@target_factory.reg_driver
@attr.s(eq=False)
class XSDBDriver(Driver, BootstrapProtocol):
    """XSDBDriver - Driver to load and debug bitstreams and bare-metal applications on AMD/Xilinx Zynq-7000 boards
    using the Xilinx System Debugger (xsdb)

    Arguments:
        image (str): optional, key in images containing the path of the bitstream, used if no
            filename is passed to load()
        serial (str): optional, serial number of the board's JTAG cable, required if several boards are connected
        timeout (int): optional, time in seconds to wait for the board and for a breakpoint to be reached
    """

    bindings = {
        "interface": {
            "USBDebugger",
            "NetworkUSBDebugger",
        },
    }

    image = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))
    serial = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))
    timeout = attr.ib(default=10, validator=attr.validators.instance_of(int))

    def __attrs_post_init__(self):
        super().__attrs_post_init__()

        if self.target.env:
            self.tool = self.target.env.config.get_tool("xsdb")
        else:
            self.tool = "xsdb"

    def _sync(self, filename):
        mf = ManagedFile(filename, self.interface)
        mf.sync_to_resource()
        return _tcl_quote(mf.get_remote_path())

    def _script(self, commands, *, mark_errors=False):
        body = [
            "connect",
            f"set cable [lg_find_cable {_tcl_quote(self.serial) if self.serial else '{}'} {self.timeout}]",
            *commands,
        ]
        if mark_errors:
            indented = "\n".join(body)
            body = [
                f"if {{[catch {{\n{indented}\n}} lg_err]}} {{",
                "    flush stdout",
                "    puts stderr {}",
                "    puts stderr $::errorInfo",
                f"    puts stderr {_ERROR_MARKER}",
                "    puts stderr $lg_err",
                "    exit 1",
                "}",
            ]
        return "\n".join([SELECT_TCL, *body])

    def _select(self, pattern):
        return f"lg_select $cable {{{pattern}}} {self.timeout}"

    def _load_elf_commands(self, filename, bitstream, ps7_init, stop_at):
        elf = self._sync(filename)
        commands = [f"lg_select_apu $cable {self.timeout}", "rst -system"]
        if bitstream is not None:
            commands += [self._select("xc7*"), f"fpga -file {self._sync(bitstream)}"]
        if ps7_init is not None:
            commands += [self._select("APU"), f"source {self._sync(ps7_init)}", "ps7_init", "ps7_post_config"]
        commands += [self._select("*Cortex-A9 MPCore #0"), "rst -processor", f"dow {elf}"]
        if stop_at is not None:
            commands += [f"bpadd {_tcl_quote(stop_at)}", f"con -block -timeout {self.timeout}"]
        else:
            commands.append("con")
        return commands

    def _run(self, commands):
        cmd = [self.tool, "-eval", self._script(commands, mark_errors=True)]
        try:
            processwrapper.check_wrapped_output(self.interface, cmd, print_on_silent_log=True)
        except subprocess.CalledProcessError as exc:
            raise _XSDBError(exc.returncode, [self.tool], output=exc.output, stderr=exc.stderr) from None

    @Driver.check_active
    @step(args=["filename"])
    def load(self, filename=None):
        """Program the FPGA with a bitstream, leaving the processors alone"""
        if filename is None and self.image is not None:
            filename = self.target.env.config.get_image_path(self.image)
        if filename is None:
            raise ValueError("No bitstream given: pass a filename to load() or set the image attribute")

        self._run([self._select("xc7*"), f"fpga -file {self._sync(filename)}"])

    @Driver.check_active
    @step(args=["filename", "bitstream", "ps7_init", "stop_at"])
    def load_elf(self, filename, *, bitstream=None, ps7_init=None, stop_at=None):
        """Reset the board, then load and start a bare-metal application on the first processor core

        The reset also clears the FPGA, so applications using it need the bitstream passed here.

        Args:
            filename (str): path of the application's ELF file
            bitstream (str): optional, path of the bitstream to program before loading the application
            ps7_init (str): optional, path of the ps7_init.tcl from the hardware export, sets up clocks and DDR
            stop_at (str): optional, symbol to stop at, returns once it has been reached
        """
        self._run(self._load_elf_commands(filename, bitstream, ps7_init, stop_at))

    @Driver.check_active
    @step(args=["filename", "bitstream", "ps7_init", "stop_at"])
    def debug(self, filename, *, bitstream=None, ps7_init=None, stop_at="main"):
        """Like load_elf(), but stay in an interactive xsdb session. Only available for local boards."""
        if isinstance(self.interface, NetworkResource):
            raise NotImplementedError("debug() is only supported for local boards")

        script = self._script(self._load_elf_commands(filename, bitstream, ps7_init, stop_at))
        try:
            subprocess.run([self.tool, "-interactive", "-eval", script], check=True)
        except subprocess.CalledProcessError as exc:
            raise _XSDBError(
                exc.returncode, [self.tool, "-interactive"], output=exc.output, stderr=exc.stderr
            ) from None
