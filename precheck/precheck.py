#!/usr/bin/env python3
import argparse
import logging
import os
import re
import subprocess
import tempfile
import time
import traceback
import xml.etree.ElementTree as ET

import gdstk
import klayout.db as pya
import klayout.rdb as rdb
import yaml
from klayout_tools import parse_lyp_layers
from pin_check import parse_def, pin_check
from precheck_failure import (
    PrecheckFailure,
    PrecheckFailureGroup,
    PrecheckWarning,
    PrecheckWarningGroup,
)
from tech_data import (
    analog_pin_rects,
    boundary_layer,
    forbidden_layers,
    lyp_filename,
    micro_forbidden_layers,
    tech_lef,
    tech_names,
    valid_layers,
)

PDK_ROOT = os.getenv("PDK_ROOT")
PDK_NAME = os.getenv("PDK") or "sky130A"
LYP_DIR = f"{PDK_ROOT}/{PDK_NAME}/libs.tech/klayout/tech"
PRECHECK_DIR = os.path.dirname(os.path.realpath(__file__))
REPORTS_PATH = os.path.join(PRECHECK_DIR, "reports")

if not PDK_ROOT:
    logging.error("PDK_ROOT environment variable not set")
    exit(1)


def has_sky130_devices(gds: str):
    for cell_name in gdstk.read_rawcells(gds):
        if cell_name.startswith("sky130_fd_"):
            return True
    return False


def load_layers(tech: str, only_valid: bool = True):
    lyp_file = f"{LYP_DIR}/{lyp_filename[tech]}"
    layers = parse_lyp_layers(lyp_file, only_valid)
    return layers


# Same patterns as LibreLane's MagicOutputProcessor
MAGIC_READ_ERROR = re.compile(r"Error while reading cell(?!.*Warning:).*")
MAGIC_LEF_READ_ERROR = re.compile(r"LEF read.*\(Error\).*")
MAGIC_LEF_OUTSIDE_SIZE = re.compile(r"LEF shapes extend to .*")


def run_magic(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Runs a Tcl script in batch Magic with the PDK's magicrc and echoes its output."""
    magic = subprocess.run(
        [
            "magic",
            "-noconsole",
            "-dnull",
            "-rcfile",
            f"{PDK_ROOT}/{PDK_NAME}/libs.tech/magic/{PDK_NAME}.magicrc",
            os.path.join(PRECHECK_DIR, script),
            *args,
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    )
    print(magic.stdout, end="")
    return magic


def magic_drc(gds: str, toplevel: str):
    logging.info(f"Running magic DRC on {gds} (module={toplevel})")

    magic = run_magic(
        "magic_drc.tcl",
        gds,
        toplevel,
        PDK_ROOT,
        f"{REPORTS_PATH}/magic_drc.txt",
        f"{REPORTS_PATH}/magic_drc.mag",
    )

    # Magic skips shapes it cannot read (e.g. a layer missing from the tech file's
    # cifinput) and still exits 0, but LibreLane fails the shuttle build on them.
    read_errors = MAGIC_READ_ERROR.findall(magic.stdout)
    if read_errors:
        raise PrecheckFailure(f"Magic could not read the GDS: {'; '.join(read_errors)}")

    if magic.returncode != 0:
        if not has_sky130_devices(gds):
            logging.warning("No sky130 devices present - was the design flattened?")
        raise PrecheckFailure("Magic DRC failed")


def magic_lef_read(lef: str, toplevel: str):
    logging.info(f"Reading {lef} with magic (module={toplevel})")

    magic = run_magic(
        "magic_lef_read.tcl",
        f"{PDK_ROOT}/{PDK_NAME}/{tech_lef[PDK_NAME]}",
        lef,
        toplevel,
    )

    # Magic skips what it cannot parse (e.g. an unknown layer) and still exits 0,
    # but LibreLane fails the shuttle build on it.
    read_errors = MAGIC_LEF_READ_ERROR.findall(magic.stdout)
    if read_errors:
        raise PrecheckFailure(f"Magic could not read the LEF: {'; '.join(read_errors)}")

    outside_size = MAGIC_LEF_OUTSIDE_SIZE.search(magic.stdout)
    if outside_size:
        raise PrecheckFailure(outside_size.group(0))

    if magic.returncode != 0:
        raise PrecheckFailure("Magic LEF read failed")


def check_drc_report(check: str, report_file: str):
    report = rdb.ReportDatabase("DRC")
    report.load(report_file)
    if report.num_items() > 0:
        raise PrecheckFailure(
            f"Klayout {check} failed with {report.num_items()} DRC violations"
        )


def klayout_custom_drc(
    check: str, script_path: str, script_vars: dict[str, str], report_vars: list[str]
):
    report_file = f"{REPORTS_PATH}/drc_{check}.xml"
    klayout_args = ["klayout", "-b", "-r", script_path]
    for k, v in script_vars.items():
        klayout_args.extend(["-rd", f"{k}={v}"])
    for k in report_vars:
        klayout_args.extend(["-rd", f"{k}={report_file}"])
    klayout = subprocess.run(klayout_args)
    if klayout.returncode != 0:
        raise PrecheckFailure(f"Klayout {check} failed")

    check_drc_report(check, report_file)


def klayout_drc(
    gds: str,
    check: str,
    script=f"{PDK_NAME}_mr.drc",
    script_dir="tech-files",
    extra_vars=[],
):
    logging.info(f"Running klayout {check} on {gds}")
    if "/" not in script:
        script = f"{script_dir}/{script}"
    script_vars = {
        check: "true",
        "input": gds,
        "thr": "1",  # single-threaded operation in sky130A_mr.drc to work around klayout bug
    }
    script_vars.update(extra_vars)
    klayout_custom_drc(check, script, script_vars, ["report", "report_file"])


def klayout_zero_area(gds: str):
    return klayout_drc(gds, "zero_area", "zeroarea.rb.drc")


def klayout_sg13g2(gds: str):
    return klayout_drc(
        gds,
        "sg13g2",
        f"{PDK_ROOT}/{PDK_NAME}/libs.tech/klayout/tech/drc/ihp-sg13g2.drc",
    )


def klayout_sg13cmos5l(gds: str):
    return klayout_drc(
        gds,
        "sg13cmos5l",
        f"{PDK_ROOT}/{PDK_NAME}/libs.tech/klayout/tech/drc/ihp-sg13cmos5l.drc",
    )


def klayout_gf180mcuD_rule_deck(gds: str, top_module: str, check: str, decks: str):
    # All gf180mcuD DRC runs go through the PDK's unified rule deck
    # (gf180mcu.drc); `decks` selects which rule groups to run (see its
    # `-rd help=true` output).
    logging.info(f"Running klayout {check} on {gds}")
    script = f"{PDK_ROOT}/{PDK_NAME}/libs.tech/klayout/tech/drc/gf180mcu.drc"
    script_vars = {
        "input": gds,
        "topcell": top_module,
        "variant": "gf180mcuD",  # metal_top=11K, mim_option=B, metal_level=5LM
        "run_mode": "deep",
        "threads": "1",  # single-threaded to work around a klayout bug
        "decks": decks,
    }
    klayout_custom_drc(check, script, script_vars, ["report"])


def klayout_gf180mcuD_antenna(gds: str, top_module: str):
    # Antenna rules only - they are part of the full deck but get their own
    # check, so the full DRC below excludes them to avoid running them twice.
    return klayout_gf180mcuD_rule_deck(gds, top_module, "antenna", "antenna")


def klayout_gf180mcuD_drc(gds: str, top_module: str):
    # Full rule deck (FEOL + BEOL + connectivity) minus density and antenna.
    # Density is excluded because user projects rely on the metal fill that is
    # added after precheck to meet it; antenna has its own check above.
    return klayout_gf180mcuD_rule_deck(
        gds, top_module, "gf180mcuD", "all,-density,-antenna"
    )


def klayout_checks(gds: str, expected_name: str, tech: str, is_micro: bool = False):
    layout = pya.Layout()
    layout.read(gds)
    layers = load_layers(tech)

    logging.info("Running top macro name check...")
    top_cell = layout.top_cell()
    if top_cell.name != expected_name:
        raise PrecheckFailure(
            f"Top macro name mismatch: expected {expected_name}, got {top_cell.name}"
        )

    logging.info("Running forbidden layer check...")
    layer_names = list(forbidden_layers[tech])
    if is_micro:
        layer_names += micro_forbidden_layers[tech]
    for layer in layer_names:
        layer_info = layers[layer]
        logging.info(f"* Checking {layer_info.name}")
        layer_index = layout.find_layer(layer_info.layer, layer_info.data_type)
        if layer_index is not None:
            raise PrecheckFailure(f"Forbidden layer {layer} found in {gds}")

    logging.info("Running prBoundary check...")
    layer_name = boundary_layer[tech]
    layer_info = layers[layer_name]
    layer_index = layout.find_layer(layer_info.layer, layer_info.data_type)
    if layer_index is None:
        calma_index = f"{layer_info.layer}/{layer_info.data_type}"
        raise PrecheckFailure(f"{layer_name} ({calma_index}) layer not found in {gds}")


def boundary_check(gds: str, template_def: str, tech: str):
    """Ensure that there are no shapes outside the project area."""
    template = parse_def(template_def)
    lib = gdstk.read_gds(gds)
    tops = lib.top_level()
    if len(tops) != 1:
        raise PrecheckFailure("GDS top level not unique")
    top = tops[0]
    ((lx, by), (rx, ty)) = top.bounding_box()
    lx = int(lx * 1000)
    by = int(by * 1000)
    rx = int(rx * 1000)
    ty = int(ty * 1000)
    if ((lx, by), (rx, ty)) != ((0, 0), (template.die_width, template.die_height)):
        if lx < 0 or by < 0 or rx > template.die_width or ty > template.die_height:
            raise PrecheckFailure("Shapes outside project area")
        else:
            raise PrecheckFailure("Boundary layer doesn't cover project area")
    layers = load_layers(tech)
    layer_name = boundary_layer[tech]
    layer_info = layers[layer_name]
    found_boundary = False
    for p in top.polygons:
        if (p.layer, p.datatype) == (layer_info.layer, layer_info.data_type):
            ((lx, by), (rx, ty)) = p.bounding_box()
            lx = int(lx * 1000)
            by = int(by * 1000)
            rx = int(rx * 1000)
            ty = int(ty * 1000)
            if ((lx, by), (rx, ty)) == (
                (0, 0),
                (template.die_width, template.die_height),
            ):
                found_boundary = True
                break
    if not found_boundary:
        raise PrecheckFailure("Missing top-level prBoundary rectangle with right size")


def power_pin_check(verilog: str, lef: str, uses_vapwr: bool):
    """Ensure that VPWR / VGND are present and have USE definitions,
    and that VAPWR is present if and only if 'uses_vapwr' is set."""
    verilog_s = open(verilog).read().replace("VPWR", "VDPWR")
    lef_s = open(lef).read().replace("VPWR", "VDPWR")

    # naive but good enough way to ignore comments
    verilog_s = re.sub("//.*", "", verilog_s)
    verilog_s = re.sub("/\\*.*?\\*/", "", verilog_s, flags=(re.DOTALL | re.MULTILINE))

    # this looks for a line beginning with "PIN", captures the name of the pin and the body up until its "END"
    PIN_PATTERN = re.compile(
        r"^\s*PIN (VPWR|VDPWR|VAPWR|VGND)\s*([\s\S]+?(?=^\s*END \1))",
        flags=re.MULTILINE,
    )

    for ft, s in (("Verilog", verilog_s), ("LEF", lef_s)):
        for pwr, ex in (("VGND", True), ("VDPWR", True), ("VAPWR", uses_vapwr)):
            if (pwr in s) and not ex:
                raise PrecheckFailure(f"{ft} contains {pwr}")
            if not (pwr in s) and ex:
                raise PrecheckFailure(f"{ft} doesn't contain {pwr}")

    for match in PIN_PATTERN.finditer(lef_s):
        pin, definition = match.groups()

        match pin:
            case "VPWR" | "VDPWR" | "VAPWR":
                if "USE POWER" not in definition:
                    raise PrecheckFailure(
                        f"{pin} does not have a corresponding 'USE POWER ;'"
                    )

            case "VGND":
                if "USE GROUND" not in definition:
                    raise PrecheckFailure(
                        f"{pin} does not have a corresponding 'USE GROUND ;'"
                    )

            case _:
                raise PrecheckFailure(f"unhandled {pin}")


def layer_check(gds: str, tech: str):
    """Check that there are no invalid layers in the GDS file."""
    layer_definition = load_layers(tech, only_valid=False)
    lib = gdstk.read_gds(gds)
    valid_layer_list = set(
        map(
            lambda layer_name: (
                (
                    layer_definition[layer_name].layer,
                    layer_definition[layer_name].data_type,
                )
                if type(layer_name) is str
                else layer_name
            ),
            valid_layers[tech],
        )
    )
    gds_layers = lib.layers_and_datatypes().union(lib.layers_and_texttypes())
    excess = gds_layers - valid_layer_list
    if excess:
        raise PrecheckFailure(f"Invalid layers in GDS: {excess}")


INVALID_CELL_NAME_CHAR = re.compile(r"[^A-Za-z0-9_$-]")


def cell_name_check(gds: str):
    """Check that cell names only use A-Z, a-z, 0-9, '_', '$' and '-' (foundry requirement)."""
    invalid = sorted(
        cell_name
        for cell_name in gdstk.read_rawcells(gds)
        if INVALID_CELL_NAME_CHAR.search(cell_name)
    )
    if invalid:
        raise PrecheckFailure(
            f"Invalid characters in cell names: {invalid}. "
            "Cell names may only contain A-Z, a-z, 0-9, '_', '$' and '-'"
        )


def urpm_nwell_check(gds: str, top_module: str):
    """Run a DRC check for urpm to nwell spacing."""
    extra_vars = {"thr": os.cpu_count(), "top_cell": top_module}
    klayout_drc(
        gds=gds, check="nwell_urpm", script="nwell_urpm.drc", extra_vars=extra_vars
    )


def hvtp_nwell_check(gds: str, top_module: str):
    """Run a DRC check for the width of hvtp inside nwell."""
    extra_vars = {"thr": os.cpu_count(), "top_cell": top_module}
    klayout_drc(
        gds=gds, check="nwell_hvtp", script="nwell_hvtp.drc", extra_vars=extra_vars
    )


def lvtn_nwell_check(gds: str, top_module: str):
    """Run a DRC check for the enclosure of lvtn by nwell."""
    extra_vars = {"thr": os.cpu_count(), "top_cell": top_module}
    klayout_drc(
        gds=gds, check="nwell_lvtn", script="nwell_lvtn.drc", extra_vars=extra_vars
    )


def special_cl_check(gds: str, top_module: str):
    """Run the foundry's extra sky130 checks: hvi width, hvntm spacing around p-taps and cfom width."""
    extra_vars = {"thr": os.cpu_count(), "top_cell": top_module}
    klayout_drc(
        gds=gds,
        check="special_cl",
        script="sky130_special_cl.drc",
        extra_vars=extra_vars,
    )


def analog_pin_check(
    gds: str,
    tech: str,
    is_analog: bool,
    uses_vapwr: bool,
    analog_pins: int,
    pinout: dict,
):
    """Check that every analog pin connects to a piece of metal
    if and only if the pin is used according to info.yaml."""
    if not is_analog:
        return

    lib = gdstk.read_gds(gds)
    top = lib.top_level()[0]
    filtered = {}

    failures = []
    warnings = []

    for pin, (rect, pin_layer, via_layers) in enumerate(
        analog_pin_rects(tech, uses_vapwr)
    ):
        for layer in [pin_layer] + via_layers:
            if layer not in filtered:
                i = len(filtered)
                lf = top.copy(f"test_lf_{i}")
                lf.flatten()
                lf.filter([layer], False)
                filtered[layer] = lf

        pin_rect = gdstk.rectangle(*rect)
        pin_ring = gdstk.boolean(
            gdstk.offset(pin_rect, 0.5), gdstk.offset(pin_rect, 0.1), "not"
        )

        pin_layer_polygons = filtered[pin_layer].polygons
        pin_layer_paths = filtered[pin_layer].paths

        connected_by_polygons = bool(gdstk.boolean(pin_layer_polygons, pin_ring, "and"))
        connected_by_paths = bool(gdstk.boolean(pin_layer_paths, pin_ring, "and"))
        connected_by_vias = False

        for via_layer in via_layers:
            via_layer_polygons = filtered[via_layer].polygons
            connected_by_vias = connected_by_vias or bool(
                gdstk.boolean(via_layer_polygons, pin_rect, "and")
            )

        connected = connected_by_polygons or connected_by_paths or connected_by_vias

        expected_pc = pin < analog_pins
        expected_pd = bool(pinout.get(f"ua[{pin}]", ""))

        if connected and not expected_pc:
            failures.append(
                PrecheckFailure(
                    f"Analog pin `ua[{pin}]` is connected to some metal but `analog_pins` is set to {analog_pins} in `info.yaml`. Either increase `analog_pins` to at least {pin+1}, or remove any metal or via adjacent to `ua[{pin}]`."
                )
            )
        elif connected and not expected_pd:
            failures.append(
                PrecheckFailure(
                    f"Analog pin `ua[{pin}]` is connected to some metal but the description of `ua[{pin}]` in the pinout section of `info.yaml` is empty. Either add a description or remove any metal or via adjacent to `ua[{pin}]`."
                )
            )
        elif not connected and expected_pc:
            warnings.append(
                PrecheckWarning(
                    f"Analog pin `ua[{pin}]` is not connected to any adjacent metal but `analog_pins` is set to {analog_pins} in `info.yaml`. Either wire up `ua[{pin}]` to your design or decrease `analog_pins` to {pin}."
                )
            )
        elif not connected and expected_pd:
            warnings.append(
                PrecheckWarning(
                    f"Analog pin `ua[{pin}]` is not connected to any adjacent metal but the description of `ua[{pin}]` in the pinout section of `info.yaml` is non-empty. Either wire up `ua[{pin}]` to your design or remove the description for the disconnected pin."
                )
            )

    if len(failures) & len(warnings):
        raise PrecheckFailureGroup(
            f"Analog pin check failed with {len(failures)} errors and {len(warnings)} warnings.",
            failures + warnings,
        )
    elif failures:
        if len(failures) == 1:
            raise failures[0]
        else:
            raise PrecheckFailureGroup(
                f"Analog pin check failed with {len(failures)} errors.", failures
            )
    elif warnings:
        if len(warnings) == 1:
            raise warnings[0]
        else:
            raise PrecheckWarningGroup(
                f"Analog pin check succeeded with {len(warnings)} warnings.", warnings
            )


def verilog_syntax_check(verilog: str):
    """Load the Verilog file into Yosys to verify it can be read successfully."""

    logging.info(f"Running Verilog syntax check on {verilog}")
    verilog_dir = os.path.dirname(verilog)
    yowasp_env = os.environ.copy()
    yowasp_env["YOWASP_MOUNT"] = f"{verilog_dir}={verilog_dir}"

    yosys = subprocess.run(
        [
            "yowasp-yosys",
            "-p",
            f'read_verilog -sv "{verilog}"',
        ],
        env=yowasp_env,
    )

    if yosys.returncode != 0:
        raise PrecheckFailure("Verilog syntax check failed")


def main():
    default_tech = PDK_NAME
    if default_tech not in tech_names:
        default_tech = tech_names[0]

    parser = argparse.ArgumentParser()
    parser.add_argument("--gds", required=True)
    parser.add_argument(
        "--tech", required=False, default=default_tech, choices=tech_names
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logging.info(f"PDK_ROOT: {PDK_ROOT}")
    logging.info(f"Tech: {args.tech}")

    if args.gds.endswith(".gds"):
        gds_stem = args.gds.removesuffix(".gds")
        gds_temp = None
        gds_file = args.gds
    elif args.gds.endswith(".oas"):
        gds_stem = args.gds.removesuffix(".oas")
        gds_temp = tempfile.NamedTemporaryFile(suffix=".gds", delete=False)
        gds_file = gds_temp.name
        logging.info(f"Converting {args.gds} to {gds_file}")
        layout = pya.Layout()
        layout.read(args.gds)
        layout.write(gds_file)
    else:
        raise PrecheckFailure("Layout file extension is neither .gds nor .oas")

    tech = args.tech
    if tech not in tech_names:
        raise PrecheckFailure(f"Invalid tech: {tech}")

    yaml_dir = os.path.dirname(args.gds)
    while not os.path.exists(f"{yaml_dir}/info.yaml"):
        yaml_dir = os.path.dirname(yaml_dir)
        if yaml_dir in ("/", ""):
            raise PrecheckFailure("info.yaml not found")
    yaml_file = f"{yaml_dir}/info.yaml"
    yaml_data = yaml.safe_load(open(yaml_file))

    wokwi_id = yaml_data["project"].get("wokwi_id", 0)
    top_module = yaml_data["project"].get("top_module", f"tt_um_wokwi_{wokwi_id}")
    assert top_module == os.path.basename(gds_stem)

    project_cfg = yaml_data.get("project", {})
    tiles = project_cfg.get("tiles", "1x1")
    analog_pins = project_cfg.get("analog_pins", 0)
    is_analog = analog_pins > 0
    is_micro = tiles == "micro"
    # "uses_3v3" is the legacy name for "uses_vapwr"; still accepted for compat.
    uses_vapwr = bool(project_cfg.get("uses_vapwr", project_cfg.get("uses_3v3", False)))
    pinout = yaml_data.get("pinout", {})
    if uses_vapwr and not is_analog:
        raise PrecheckFailure("Projects with VAPWR power need at least one analog pin")
    if is_micro and is_analog:
        raise PrecheckFailure("Micro tile projects cannot have analog pins")
    if is_micro and tech not in micro_forbidden_layers:
        raise PrecheckFailure(f"Micro tiles are not supported on {tech}")
    def_root = f"../tech/{tech}/def"
    if is_analog:
        analog_def = f"{def_root}/analog/tt_analog_{tiles}"
        if uses_vapwr:
            # gf180's second supply rail is "pgvaa" (its core is already 3v3, so
            # "_3v3" is a misnomer); fall back to "_3v3" for techs that use it.
            template_def = f"{analog_def}_pgvaa.def"
            if not os.path.exists(template_def):
                template_def = f"{analog_def}_3v3.def"
        else:
            template_def = f"{analog_def}.def"
    elif tech in ("ihp-sg13g2", "ihp-sg13cmos5l", "gf180mcuD"):
        template_def = f"{def_root}/tt_block_{tiles}_pgvdd.def"
    else:
        template_def = f"{def_root}/tt_block_{tiles}_pg.def"
    logging.info(f"using def template {template_def}")

    gds_dir = os.path.dirname(gds_stem)
    lef_file = gds_stem + ".lef"
    lef_file_alt = os.path.join(
        gds_dir, "..", "lef", os.path.basename(gds_stem) + ".lef"
    )
    if not os.path.exists(lef_file) and os.path.exists(lef_file_alt):
        lef_file = lef_file_alt
    verilog_file = gds_stem + ".v"

    checks = [
        {
            "name": "Magic DRC",
            "check": lambda: magic_drc(gds_file, top_module),
            "techs": ["sky130A"],
        },
        {
            "name": "Magic LEF read",
            "check": lambda: magic_lef_read(lef_file, top_module),
            "techs": list(tech_lef),
        },
        {
            "name": "KLayout FEOL",
            "check": lambda: klayout_drc(gds_file, "feol"),
            "techs": ["sky130A"],
        },
        {
            "name": "KLayout BEOL",
            "check": lambda: klayout_drc(gds_file, "beol"),
            "techs": ["sky130A"],
        },
        {
            "name": "KLayout offgrid",
            "check": lambda: klayout_drc(gds_file, "offgrid"),
            "techs": ["sky130A"],
        },
        {
            "name": "KLayout pin label overlapping drawing",
            "check": lambda: klayout_drc(
                gds_file,
                "pin_label_purposes_overlapping_drawing",
                "pin_label_purposes_overlapping_drawing.rb.drc",
            ),
        },
        {
            "name": "KLayout SG13G2 DRC",
            "check": lambda: klayout_sg13g2(gds_file),
            "techs": ["ihp-sg13g2"],
        },
        {
            "name": "KLayout SG13CMOS5L DRC",
            "check": lambda: klayout_sg13cmos5l(gds_file),
            "techs": ["ihp-sg13cmos5l"],
        },
        {"name": "KLayout zero area", "check": lambda: klayout_zero_area(gds_file)},
        {
            "name": "KLayout Checks",
            "check": lambda: klayout_checks(gds_file, top_module, tech, is_micro),
        },
        {
            "name": "Pin check",
            "check": lambda: pin_check(
                gds_file, lef_file, template_def, top_module, uses_vapwr, tech, is_micro
            ),
        },
        {
            "name": "Boundary check",
            "check": lambda: boundary_check(gds_file, template_def, tech),
        },
        {
            "name": "Power pin check",
            "check": lambda: power_pin_check(verilog_file, lef_file, uses_vapwr),
            "techs": ["sky130A", "gf180mcuD"],
        },
        {"name": "Layer check", "check": lambda: layer_check(gds_file, tech)},
        {"name": "Cell name check", "check": lambda: cell_name_check(gds_file)},
        {
            "name": "urpm/nwell check",
            "check": lambda: urpm_nwell_check(gds_file, top_module),
            "techs": ["sky130A"],
        },
        {
            "name": "hvtp/nwell check",
            "check": lambda: hvtp_nwell_check(gds_file, top_module),
            "techs": ["sky130A"],
        },
        {
            "name": "lvtn/nwell check",
            "check": lambda: lvtn_nwell_check(gds_file, top_module),
            "techs": ["sky130A"],
        },
        {
            "name": "Special CL check",
            "check": lambda: special_cl_check(gds_file, top_module),
            "techs": ["sky130A"],
        },
        {
            "name": "KLayout GF180MCU DRC",
            "check": lambda: klayout_gf180mcuD_drc(gds_file, top_module),
            "techs": ["gf180mcuD"],
        },
        {
            "name": "Antenna check",
            "check": lambda: klayout_gf180mcuD_antenna(gds_file, top_module),
            "techs": ["gf180mcuD"],
        },
        {
            "name": "Analog pin check",
            "check": lambda: analog_pin_check(
                gds_file, tech, is_analog, uses_vapwr, analog_pins, pinout
            ),
            "techs": ["sky130A", "ihp-sg13g2", "ihp-sg13cmos5l", "gf180mcuD"],
        },
        {
            "name": "Verilog syntax check",
            "check": lambda: verilog_syntax_check(verilog_file),
        },
    ]

    testsuite = ET.Element("testsuite", name="Tiny Tapeout Prechecks")
    error_count = 0
    warning_count = 0
    markdown_table = "# Tiny Tapeout Precheck Results\n\n"
    markdown_table += "| Check | Result |\n|-----------|--------|\n"
    for check in checks:
        name = check["name"]
        if "techs" in check and tech not in check["techs"]:
            continue
        start_time = time.time()
        test_case = ET.SubElement(testsuite, "testcase", name=name)
        try:
            check["check"]()
            elapsed_time = time.time() - start_time
            markdown_table += f"| {name} | ✅ |\n"
            test_case.set("time", str(round(elapsed_time, 2)))
        except (PrecheckWarning, PrecheckWarningGroup) as e:
            warning_count += 1
            elapsed_time = time.time() - start_time
            if type(e) is PrecheckWarning:
                markdown_table += f"| {name} | ⚠️ Warning: {str(e)} |\n"
            else:
                for warn in e.exceptions:
                    markdown_table += f"| {name} | ⚠️ Warning: {str(warn)} |\n"
            test_case.set("time", str(round(elapsed_time, 2)))
            warning = ET.SubElement(test_case, "warning", message=str(e))
            warning.text = traceback.format_exc()
        except Exception as e:
            error_count += 1
            elapsed_time = time.time() - start_time
            markdown_table += f"| {name} | ❌ Fail: {str(e)} |\n"
            if type(e) is PrecheckFailureGroup:
                for err in e.exceptions:
                    if type(err) is PrecheckWarning:
                        markdown_table += f"| {name} | ⚠️ Warning: {str(err)} |\n"
                    else:
                        markdown_table += f"| {name} | ❌ Fail: {str(err)} |\n"
            test_case.set("time", str(round(elapsed_time, 2)))
            error = ET.SubElement(test_case, "error", message=str(e))
            error.text = traceback.format_exc()
    markdown_table += "\n"
    markdown_table += "In case of failure, please reach out on [discord](https://tinytapeout.com/discord) for assistance."

    testsuites = ET.Element("testsuites")
    testsuites.append(testsuite)
    xunit_report = ET.ElementTree(testsuites)
    ET.indent(xunit_report, space="  ", level=0)
    xunit_report.write(f"{REPORTS_PATH}/results.xml", encoding="unicode")

    with open(f"{REPORTS_PATH}/results.md", "w") as f:
        f.write(markdown_table)

    if gds_temp is not None:
        gds_temp.close()
        os.unlink(gds_temp.name)

    if error_count > 0:
        logging.error(f"Precheck failed for {args.gds}! 😭")
        logging.error(f"See {REPORTS_PATH} for more details")
        logging.error(f"Markdown report:\n{markdown_table}")
        exit(1)
    else:
        if warning_count > 0:
            logging.warning(f"Precheck passed for {args.gds} with warnings! ⚠️")
            logging.warning(f"See {REPORTS_PATH} for more details")
            logging.warning(f"Markdown report:\n{markdown_table}")
        else:
            logging.info(f"Precheck passed for {args.gds}! 🎉")


if __name__ == "__main__":
    main()
