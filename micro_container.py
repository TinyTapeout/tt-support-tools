# SPDX-License-Identifier: Apache-2.0

"""Micro tile containers. The generic container (microtile/container) is a 1x1 tile
with four placeholder slots for micro tiles; the filler (microtile/filler) goes in
the empty ones.

python micro_container.py prepare|collect <pdk> writes the configs of the container
and the filler, and checks their LibreLane runs, outside a shuttle (tools CI)."""

import argparse
import glob
import json
import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, NamedTuple, Sequence, Tuple, cast

import klayout.db as pya
import yaml

from config_utils import override_config, read_json_config
from librelane_utils import librelane_user_config, write_oas, write_pdk_json
from project_info import MICRO_TILE_SIZE
from tech import TechName, tech_map, tile_sizes

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
BUILD_DIR = os.path.join(SCRIPT_DIR, "microtile", "build")

PLACEHOLDER = "tt_microtile_slot"
GENERIC_CONTAINER = "tt_um_microtile_container"
FILLER = "tt_um_microtile_filler"
# The macros hardened from microtile/<source>
HARDENED_MACROS = {GENERIC_CONTAINER: "container", FILLER: "filler"}
GROUP_SIZE = 4

Box = Tuple[float, float, float, float]
GdsLayer = Tuple[int, int]
POWER_NETS = ("VPWR", "VGND")


@dataclass(frozen=True)
class MicroContainerTech:
    # Standard cell site, and the core margins of a micro tile in sites (x) and rows (y)
    site: Tuple[float, float]
    margin_sites: Tuple[int, int]
    # Via from the pin layer up to the container's layer (tech.project_top_metal_layer)
    pin_via: str
    # Gate area the placeholder declares on each input: the smallest gate of the library
    input_gate_area: float
    # Spacing container metal keeps from a slot, per micro tile routing layer: the worst
    # case (wide metal) for micro tile metal at its outline
    edge_clearance: Dict[str, float]
    # Spacing the router keeps from an obstruction, per layer it routes on
    router_spacing: Dict[str, float]
    # Jumper on each pin, outside the slot: pin layer pad of the via (x, y), landing pad
    # (x, y) and its offset from the pin, free metal around the landing pad, via size,
    # half width of the bridge
    via_pad: Tuple[float, float]
    landing: Tuple[float, float]
    jump: float
    landing_clearance: float
    via_size: float
    bridge_half_width: float
    # Space between the slots of a column
    slot_gap: float


MICRO_CONTAINER_TECH: Dict[TechName, MicroContainerTech] = {
    "sky130A": MicroContainerTech(
        site=(0.46, 2.72),
        margin_sites=(6, 1),
        pin_via="via3",
        input_gate_area=0.126,
        # li.3; met1.3a/b, met2.3a/b (> 3 um wide); met3.3c/d (> 3 um wide)
        edge_clearance={"li1": 0.17, "met1": 0.28, "met2": 0.28, "met3": 0.4},
        router_spacing={"met1": 0.14, "met2": 0.14, "met3": 0.3},
        via_pad=(0.38, 0.32),
        landing=(0.64, 0.38),
        jump=1.36,
        landing_clearance=0.6,
        via_size=0.2,
        bridge_half_width=0.165,
        # The largest spacing between two micro tiles across the gap: met3.3d (wide met3).
        # nwell.2a (1.27 um) is larger, but the core margins keep cell nwell 2.5 um inside.
        slot_gap=0.4,
    ),
}


class MicroTileError(Exception):
    pass


def get_tech(pdk: TechName) -> MicroContainerTech:
    if pdk not in MICRO_CONTAINER_TECH:
        raise MicroTileError(f"micro tile containers are not available for {pdk}")
    return MICRO_CONTAINER_TECH[pdk]


def tile_size(pdk: TechName, tiles: str) -> Tuple[float, float]:
    _, _, width, height = map(float, tile_sizes(pdk)[tiles].split())
    return width, height


def pin_layer(pdk: TechName) -> str:
    return str(tech_map[pdk].micro_librelane_config["PDN_HORIZONTAL_LAYER"])


def gds_layer(pdk: TechName, layer: str, purpose: str = "drawing") -> GdsLayer:
    """GDS layer/datatype of a layer name and purpose (tech.gds_layers)."""
    return tech_map[pdk].gds_layers[f"{layer}.{purpose}"]


class Pin(NamedTuple):
    name: str
    direction: str
    layer: str
    box: Box


class MicroTileInterface(NamedTuple):
    width: float
    height: float
    # Signal pins, in the order of the DEF template
    pins: List[Pin]
    # Power stripes on the pin layer, per net
    stripes: Dict[str, List[Box]]


def micro_tile_interface(pdk: TechName) -> MicroTileInterface:
    """Outline, signal pins (DEF template) and power stripes of a micro tile."""
    t = MICRO_CONTAINER_TECH[pdk]
    tech = tech_map[pdk]
    width, height = tile_size(pdk, MICRO_TILE_SIZE)
    def_file = f"tt_block_{MICRO_TILE_SIZE}_{tech.def_suffix}.def"
    template = os.path.join(SCRIPT_DIR, "tech", pdk, "def", def_file)
    with open(template) as f:
        template_text = f.read()
    units = re.search(r"UNITS DISTANCE MICRONS (\d+) ;", template_text)
    if units is None:
        raise MicroTileError(f"no UNITS DISTANCE MICRONS in {template}")
    per_um = int(units.group(1))
    pins: List[Pin] = []
    for name, direction, layer, x1, y1, x2, y2, ox, oy in re.findall(
        r"- (\S+) \+ NET \S+ \+ DIRECTION (\w+) \+ USE SIGNAL\s+\+ PORT\s+"
        r"\+ LAYER (\w+) \( (-?\d+) (-?\d+) \) \( (-?\d+) (-?\d+) \)\s+\+ PLACED \( (\d+) (\d+) \)",
        template_text,
    ):
        x_1, y_1, x_2, y_2 = (
            (int(o) + int(d)) / per_um
            for o, d in ((ox, x1), (oy, y1), (ox, x2), (oy, y2))
        )
        pins.append(Pin(name, direction, layer, (x_1, y_1, x_2, y_2)))
    assert len(pins) == 18, f"expected 18 signal pins in {template}"

    pdn = tech.micro_librelane_config
    mx = round(t.margin_sites[0] * t.site[0], 3)
    my = round(t.margin_sites[1] * t.site[1], 3)
    right, top = round(width - mx, 3), round(height - my, 3)
    w, pitch, offset, spacing = (
        float(pdn[k])
        for k in ("PDN_HWIDTH", "PDN_HPITCH", "PDN_HOFFSET", "PDN_HSPACING")
    )
    stripes: Dict[str, List[Box]] = {"VPWR": [], "VGND": []}
    y = round(my + offset, 3)
    while round(y + w / 2, 3) <= top:
        stripes["VPWR"].append((mx, round(y - w / 2, 3), right, round(y + w / 2, 3)))
        yg = round(y + w + spacing, 3)
        if round(yg + w / 2, 3) <= top:
            stripes["VGND"].append(
                (mx, round(yg - w / 2, 3), right, round(yg + w / 2, 3))
            )
        y = round(y + pitch, 3)
    return MicroTileInterface(width, height, pins, stripes)


def slot_size(pdk: TechName) -> Tuple[float, float]:
    """The placeholder: the micro tile and, beyond its pin edge, the jumpers."""
    t = MICRO_CONTAINER_TECH[pdk]
    width, height = tile_size(pdk, MICRO_TILE_SIZE)
    return round(width + t.edge_clearance[pin_layer(pdk)] + t.landing[0], 3), height


def slots(pdk: TechName) -> List[Tuple[Tuple[float, float], str]]:
    """Origin of the micro tile outline and orientation of each slot, in order."""
    t = MICRO_CONTAINER_TECH[pdk]
    width, height = tile_size(pdk, MICRO_TILE_SIZE)
    x = round(tile_size(pdk, "1x1")[0] - width, 3)
    y = round(height + t.slot_gap, 3)
    return [((0, 0), "N"), ((x, 0), "FN"), ((0, y), "N"), ((x, y), "FN")]


def slot_trans(pdk: TechName, slot: int) -> pya.DCplxTrans:
    """Placement of a micro tile (or of the placeholder) in a slot."""
    (x, y), orientation = slots(pdk)[slot]
    if orientation == "N":
        return pya.DCplxTrans(pya.DVector(x, y))
    width = tile_size(pdk, MICRO_TILE_SIZE)[0]
    return pya.DCplxTrans(1, 180, True, pya.DVector(x + width, y))


def jumper(pdk: TechName, r: Box) -> Tuple[Box, List[Tuple[str, Box]]]:
    """The jumper on a pin: the pin extended out of the slot, a via up to a bridge and a
    via down onto a landing pad (the placeholder's pin). Returns the pad, the shapes."""
    t = MICRO_CONTAINER_TECH[pdk]
    pin = pin_layer(pdk)
    bridge = tech_map[pdk].project_top_metal_layer
    x1, y1, x2, y2 = r
    cy = (y1 + y2) / 2
    by = cy + t.jump
    px1 = x2 + t.edge_clearance[pin]
    px2 = px1 + t.via_pad[0]
    cx = (px1 + px2) / 2

    def box(a: float, b: float, c: float, d: float) -> Box:
        return (round(a, 3), round(b, 3), round(c, 3), round(d, 3))

    v = t.via_size / 2
    h = t.bridge_half_width
    landing = box(px1, by - t.landing[1] / 2, px1 + t.landing[0], by + t.landing[1] / 2)
    shapes = [
        (pin, box(x1, y1, px2, y2)),
        (pin, box(px1, cy - t.via_pad[1] / 2, px2, cy + t.via_pad[1] / 2)),
        (t.pin_via, box(cx - v, cy - v, cx + v, cy + v)),
        (bridge, box(cx - h, cy - h, cx + h, by + h)),
        (t.pin_via, box(cx - v, by - v, cx + v, by + v)),
        (pin, landing),
    ]
    return landing, shapes


def insert_jumpers(pdk: TechName, layout: pya.Layout, cell: pya.Cell, trans):
    for p in micro_tile_interface(pdk).pins:
        for layer, box in jumper(pdk, p.box)[1]:
            cell.shapes(layout.layer(*gds_layer(pdk, layer))).insert(
                pya.DBox(*box).transformed(trans)
            )


def draw_interface(pdk: TechName, layout: pya.Layout, cell: pya.Cell):
    """Draws and labels the signal pins and power stripes of a micro tile."""
    pin = pin_layer(pdk)
    _, _, pins, stripes = micro_tile_interface(pdk)
    shapes = [(name, r) for name, _, _, r in pins]
    shapes += [(net, s) for net in stripes for s in stripes[net]]
    for name, r in shapes:
        box = pya.DBox(*r)
        cell.shapes(layout.layer(*gds_layer(pdk, pin))).insert(box)
        cell.shapes(layout.layer(*gds_layer(pdk, pin, "pin"))).insert(box)
        cell.shapes(layout.layer(*gds_layer(pdk, pin, "label"))).insert(
            pya.DText(name, box.center().x, box.center().y)
        )


def write_placeholder(pdk: TechName, out_dir: str):
    """Writes the slot macro (LEF, GDS, Verilog) the generic container is hardened
    with: the micro tile's interface and origin, and the jumpers."""
    t = MICRO_CONTAINER_TECH[pdk]
    width, height, pins, stripes = micro_tile_interface(pdk)
    pin = pin_layer(pdk)
    slot_width, slot_height = slot_size(pdk)
    os.makedirs(out_dir, exist_ok=True)

    def rect(r) -> str:
        return "RECT " + " ".join(f"{v:.3f}" for v in r) + " ;"

    lef = [
        "VERSION 5.7 ;",
        "  NOWIREEXTENSIONATPIN ON ;",
        '  DIVIDERCHAR "/" ;',
        '  BUSBITCHARS "[]" ;',
        f"MACRO {PLACEHOLDER}",
        "  CLASS BLOCK ;",
        f"  FOREIGN {PLACEHOLDER} ;",
        "  ORIGIN 0.000 0.000 ;",
        f"  SIZE {slot_width:.3f} BY {slot_height:.3f} ;",
    ]
    for net, use in (("VGND", "GROUND"), ("VPWR", "POWER")):
        lef += [f"  PIN {net}", "    DIRECTION INOUT ;", f"    USE {use} ;"]
        for stripe in stripes[net]:
            lef += [
                "    PORT",
                f"      LAYER {pin} ;",
                f"        {rect(stripe)}",
                "    END",
            ]
        lef += [f"  END {net}"]
    for name, direction, layer, r in pins:
        lef += [f"  PIN {name}", f"    DIRECTION {direction} ;", "    USE SIGNAL ;"]
        if direction == "INPUT":
            lef += [f"    ANTENNAGATEAREA {t.input_gate_area:.6f} ;"]
        lef += [
            "    PORT",
            f"      LAYER {layer} ;",
            f"        {rect(jumper(pdk, r)[0])}",
            "    END",
            f"  END {name}",
        ]
    lef += ["  OBS"]
    # The pin layer is obstructed but for the landing pads and the power stripes, the
    # layers below it over the micro tile and as far beyond it as the router may come
    dbu = 0.001
    outline = pya.Region(pya.DBox(0, 0, slot_width, slot_height).to_itype(dbu))
    free = pya.Region()
    for p in pins:
        lx1, ly1, lx2, ly2 = jumper(pdk, p.box)[0]
        free.insert(
            pya.DBox(
                lx1, ly1 - t.landing_clearance, slot_width, ly2 + t.landing_clearance
            ).to_itype(dbu)
        )
    for r in [s for net in stripes.values() for s in net]:
        free.insert(pya.DBox(*r).to_itype(dbu))
    for layer in t.edge_clearance:
        if layer == pin:
            obs = outline - free
        else:
            reach = width
            if layer in t.router_spacing:
                reach += t.edge_clearance[layer] - t.router_spacing[layer]
            obs = pya.Region(pya.DBox(0, 0, reach, slot_height).to_itype(dbu))
        lef += [f"      LAYER {layer} ;"]
        for trap in obs.decompose_trapezoids_to_region().each():
            b = trap.bbox().to_dtype(dbu)
            lef += [f"        {rect((b.left, b.bottom, b.right, b.top))}"]
    for jumper_layer in (t.pin_via, tech_map[pdk].project_top_metal_layer):
        lef += [f"      LAYER {jumper_layer} ;"]
        for p in pins:
            for shape_layer, jumper_box in jumper(pdk, p.box)[1]:
                if shape_layer == jumper_layer:
                    lef += [f"        {rect(jumper_box)}"]
    lef += ["  END", f"END {PLACEHOLDER}", "END LIBRARY", ""]
    with open(os.path.join(out_dir, f"{PLACEHOLDER}.lef"), "w") as f:
        f.write("\n".join(lef))

    layout = pya.Layout()
    layout.dbu = dbu
    cell = layout.create_cell(PLACEHOLDER)
    cell.shapes(layout.layer(*tech_map[pdk].prboundary_layer)).insert(
        pya.DBox(0, 0, slot_width, slot_height)
    )
    draw_interface(pdk, layout, cell)
    insert_jumpers(pdk, layout, cell, pya.DTrans())
    layout.write(os.path.join(out_dir, f"{PLACEHOLDER}.gds"))

    with open(os.path.join(out_dir, f"{PLACEHOLDER}.v"), "w") as f:
        f.write(
            f"""// Placeholder for a micro tile: black box with the micro tile ports
(* blackbox *)
module {PLACEHOLDER} (
    inout  wire       VPWR,
    inout  wire       VGND,
    input  wire       clk,
    input  wire       rst_n,
    input  wire [7:0] ui_in,
    output wire [7:0] uo_out
);
endmodule
"""
        )


def container_config(pdk: TechName) -> Dict[str, Any]:
    """LibreLane settings of the generic container that follow from the slots:
    placement, obstructions that keep edge_clearance from the slots, power."""
    t = MICRO_CONTAINER_TECH[pdk]
    pin = pin_layer(pdk)
    die_width = tile_size(pdk, "1x1")[0]
    width, height = tile_size(pdk, MICRO_TILE_SIZE)
    slot_width, slot_height = slot_size(pdk)
    instances = {}
    for slot, (_, orientation) in enumerate(slots(pdk)):
        box = pya.DBox(0, 0, slot_width, slot_height).transformed(slot_trans(pdk, slot))
        instances[f"proj{slot + 1}"] = {
            "location": [round(box.left, 3), round(box.bottom, 3)],
            "orientation": orientation,
        }

    def obstruction(layer: str, x1: float, y1: float, x2: float, y2: float) -> str:
        return " ".join([layer] + [str(round(v, 3)) for v in (x1, y1, x2, y2)])

    # Each column from the die edge to the micro tiles' pin edge (on the pin layer to
    # the jumpers), and between the jumpers and the die edge over the gap and the top
    top = 2 * height + t.slot_gap
    obstructions = []
    for layer, spacing in t.router_spacing.items():
        reach = t.edge_clearance[layer] - spacing
        x = width + (t.edge_clearance[layer] if layer == pin else reach)
        obstructions += [
            obstruction(layer, 0, 0, x, top + reach),
            obstruction(layer, die_width - x, 0, die_width, top + reach),
        ]
    x = width + t.edge_clearance[pin]
    reach = t.edge_clearance[pin] - t.router_spacing[pin]
    for x1, x2 in ((x, slot_width), (die_width - slot_width, die_width - x)):
        for y1, y2 in ((height, height + t.slot_gap), (top, top + reach)):
            obstructions.append(obstruction(pin, x1, y1, x2, y2))
    return {
        "MACROS": {
            PLACEHOLDER: {
                "instances": instances,
                "gds": [f"dir::../macros/{PLACEHOLDER}.gds"],
                "lef": [f"dir::../macros/{PLACEHOLDER}.lef"],
                "pnl": [f"dir::../macros/{PLACEHOLDER}.v"],
            }
        },
        "ROUTING_OBSTRUCTIONS": obstructions,
        "PDN_HORIZONTAL_LAYER": pin,
        "PDN_MACRO_CONNECTIONS": [f"proj[1-{GROUP_SIZE}] VPWR VGND VPWR VGND"],
    }


# --- Micro tile checks ----------------------------------------------------------------


def template_interface(pdk: TechName):
    """What lef_interface() returns for a micro tile that fits."""
    width, height, pins, stripes = micro_tile_interface(pdk)
    result = [(name, layer, r) for name, _, layer, r in pins]
    result += [(net, pin_layer(pdk), s) for net in stripes for s in stripes[net]]
    return (width, height), sorted(result)


def lef_pins(lef_text: str) -> Dict[str, List[Tuple[str, Box]]]:
    """The (layer, rectangle) shapes of each pin of a LEF macro."""
    pins: Dict[str, List[Tuple[str, Box]]] = {}
    for name, body in re.findall(
        r"^  PIN (\S+)\n(.*?)^  END \1$", lef_text, re.S | re.M
    ):
        layer = ""
        for kind, value in re.findall(r"\b(LAYER|RECT) ([^;]+?) ;", body):
            if kind == "LAYER":
                layer = value
            else:
                box = tuple(round(float(v), 3) for v in value.split())
                pins.setdefault(name, []).append((layer, cast(Box, box)))
    return pins


def lef_interface(lef_text: str, layers: Sequence[str]):
    """Size of a LEF macro, and the shapes of its pins on `layers`."""
    match = re.search(r"SIZE ([\d.]+) BY ([\d.]+)", lef_text)
    size = (float(match.group(1)), float(match.group(2))) if match else None
    shapes = [
        (name, layer, box)
        for name, ports in lef_pins(lef_text).items()
        for layer, box in ports
        if layer in layers
    ]
    return size, sorted(shapes)


def micro_tile_layout_path(micro_dir: str, macro: str) -> str:
    for ext in ("oas", "gds"):
        path = os.path.join(micro_dir, f"{macro}.{ext}")
        if os.path.exists(path):
            return path
    raise MicroTileError(f"{macro}: no {macro}.oas or {macro}.gds in {micro_dir}")


def check_micro_tile(pdk: TechName, micro_dir: str, macro: str) -> List[str]:
    """What keeps a micro tile out of the container: pins or power stripes off the
    template, and power ports on metal not labeled with their net (LVS of the container
    misses a VGND port on other metal: the substrate joins the grounds)."""
    pin = pin_layer(pdk)
    with open(os.path.join(micro_dir, f"{macro}.lef")) as f:
        lef_text = f.read()
    errors = []
    layers = (pin, tech_map[pdk].project_top_metal_layer)
    if lef_interface(lef_text, layers) != template_interface(pdk):
        errors.append(
            "pins or power stripes are not at the micro tile template positions"
        )

    layout = pya.Layout()
    layout.read(micro_tile_layout_path(micro_dir, macro))
    top = layout.cell(macro)
    if top is None:
        return errors + [f"no cell {macro} in its layout"]
    index = layout.find_layer(*gds_layer(pdk, pin))
    metal = pya.Region() if index is None else pya.Region(top.begin_shapes_rec(index))
    metal.merge()
    labels = {net: pya.Region() for net in POWER_NETS}
    for purpose in ("pin", "label"):
        index = layout.find_layer(*gds_layer(pdk, pin, purpose))
        if index is None:
            continue
        for shape in top.shapes(index).each(pya.Shapes.STexts):
            if shape.text_string in labels:
                p = pya.Point() + shape.text_pos
                labels[shape.text_string].insert(pya.Box(p, p).enlarged(1, 1))
    ports = lef_pins(lef_text)
    for net in POWER_NETS:
        for layer, s in ports.get(net, []):
            if layer != pin:
                continue
            port = pya.Region(pya.DBox(*s).to_itype(layout.dbu))
            if not (port - metal).is_empty():
                errors.append(
                    f"{net} port {s} on {pin} in the LEF is not all {pin} in the layout"
                )
                continue
            under = metal.interacting(port)
            nets = [
                n for n in POWER_NETS if not under.interacting(labels[n]).is_empty()
            ]
            if nets != [net]:
                errors.append(
                    f"{net} port {s} on {pin} in the LEF is on {pin} labeled "
                    f"{', '.join(nets) or 'with no power net'} in the layout"
                )
    return errors


# --- Build: the generic container and the filler -------------------------------------

# Metrics of a LibreLane run (final/metrics.json) that must be 0; timing in all corners
SIGNOFF_METRICS = (
    "route__drc_errors",
    "magic__drc_error__count",
    "magic__illegal_overlap__count",
    "design__lvs_error__count",
    "antenna__violating__nets",
    "antenna__violating__pins",
    "design__power_grid_violation__count",
    "timing__setup_vio__count",
    "timing__hold_vio__count",
)


def build_dir(pdk: TechName) -> str:
    return os.path.join(BUILD_DIR, pdk)


def views_dir(pdk: TechName) -> str:
    return os.path.join(build_dir(pdk), "views")


def prepare(pdk: TechName) -> List[str]:
    """Writes the LibreLane configurations of the generic container and the filler.
    Returns their paths."""
    get_tech(pdk)
    shutil.rmtree(build_dir(pdk), ignore_errors=True)
    os.makedirs(build_dir(pdk))
    configs = []
    for macro, source in HARDENED_MACROS.items():
        src = os.path.join(SCRIPT_DIR, "microtile", source)
        work = os.path.join(build_dir(pdk), macro)
        shutil.copytree(os.path.join(src, "src"), os.path.join(work, "src"))
        with open(os.path.join(src, "info.yaml")) as f:
            info = yaml.safe_load(f)["project"]
        overrides = librelane_user_config(
            pdk,
            info["tiles"],
            macro,
            [f"dir::{s}" for s in info["source_files"]],
            os.path.join(SCRIPT_DIR, "tech", pdk),
        )
        if macro == GENERIC_CONTAINER:
            write_placeholder(pdk, os.path.join(work, "macros"))
            overrides.update(container_config(pdk))
        config = override_config(
            read_json_config(os.path.join(work, "src", "config.json")), overrides
        )
        path = os.path.join(work, "src", "config_merged.json")
        with open(path, "w") as f:
            json.dump(config, f, indent=2)
            f.write("\n")
        configs.append(path)
    return configs


def last_run(pdk: TechName, macro: str) -> str:
    runs = sorted(
        glob.glob(os.path.join(build_dir(pdk), macro, "src", "runs", "*", "final"))
    )
    if not runs:
        raise MicroTileError(f"{macro}: no finished LibreLane run in {build_dir(pdk)}")
    return os.path.dirname(runs[-1])


def lef_inside_macro(lef: str) -> str:
    """The LEF without the rectangles outside its macro's SIZE. Magic on gf180mcuD reads
    the placeholder's boundary too wide and writes the jumpers of the mirrored slots
    outside the container; its abstract covers them already."""
    size = re.search(r"SIZE ([\d.]+) BY ([\d.]+)", lef)
    if size is None:
        raise MicroTileError("no SIZE in the LEF")
    die = pya.DBox(0, 0, float(size.group(1)), float(size.group(2)))
    lines = []
    for line in lef.splitlines(keepends=True):
        rect = re.match(r"\s+RECT ([\d.-]+) ([\d.-]+) ([\d.-]+) ([\d.-]+) ;", line)
        if rect is None or pya.DBox(*map(float, rect.groups())).inside(die):
            lines.append(line)
    # LAYER statements left without a RECT
    return re.sub(r"\n\s+LAYER \S+ ;(?=\n\s+(?:LAYER|END)\b)", "", "".join(lines))


def collect(pdk: TechName) -> str:
    """Checks the last LibreLane runs of the generic container and the filler, and
    writes the views assemble() reads. Returns their directory."""
    get_tech(pdk)
    tech = tech_map[pdk]
    out = views_dir(pdk)
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)
    resolved_runs = {}
    for macro in HARDENED_MACROS:
        run = last_run(pdk, macro)
        final = os.path.join(run, "final")
        with open(os.path.join(final, "metrics.json")) as f:
            metrics = json.load(f)
        failed = [
            f"{k} {metrics.get(k)}" for k in SIGNOFF_METRICS if metrics.get(k) != 0
        ]
        if failed:
            raise MicroTileError(f"{macro} ({run}): {', '.join(failed)}")
        with open(os.path.join(run, "resolved.json")) as f:
            resolved_runs[macro] = json.load(f)
        write_oas(
            os.path.join(final, "gds", f"{macro}.gds"),
            os.path.join(out, f"{macro}.oas"),
            pdk,
        )
        with open(os.path.join(final, "lef", f"{macro}.lef")) as f:
            lef = lef_inside_macro(f.read())
        with open(os.path.join(out, f"{macro}.lef"), "w") as f:
            f.write(lef)
        netlist = tech.netlist_type
        shutil.copy(
            os.path.join(final, netlist, f"{macro}.{netlist}.v"),
            os.path.join(out, f"{macro}.v"),
        )
    # The PDK of the generic container's run: every assembled container is that layout,
    # and the LVS of an assembled container takes its PDK files from that run too
    write_pdk_json(
        tech, resolved_runs[GENERIC_CONTAINER], os.path.join(out, "pdk.json")
    )
    errors = check_views(pdk, out)
    if errors:
        raise MicroTileError(
            "the hardened views break the container's guarantees:\n" + "\n".join(errors)
        )
    return out


def own_region(layout: pya.Layout, top: pya.Cell, layer: GdsLayer, skip) -> pya.Region:
    """Shapes of `top` and its subcells on `layer`, without the cells in `skip`."""
    index = layout.find_layer(*layer)
    if index is None:
        return pya.Region()
    it = top.begin_shapes_rec(index)
    it.unselect_cells([c.cell_index() for c in skip])
    return pya.Region(it).merged()


def check_views(pdk: TechName, views: str) -> List[str]:
    """What the container's guarantees need from the hardened views: nothing of the
    container in a slot but power vias, in the micro tile's power stripes under
    container stripes of the same net and on every stripe; edge_clearance around the
    slots; a filler that fits. Returns the problems."""
    t = get_tech(pdk)
    pin = pin_layer(pdk)
    bridge = tech_map[pdk].project_top_metal_layer
    layout = pya.Layout()
    layout.read(os.path.join(views, f"{GENERIC_CONTAINER}.oas"))
    top = layout.cell(GENERIC_CONTAINER)
    slot_cell = layout.cell(PLACEHOLDER)
    if top is None or slot_cell is None:
        return [
            f"{GENERIC_CONTAINER}.oas has no cell {GENERIC_CONTAINER} or no cell {PLACEHOLDER}"
        ]
    with open(os.path.join(views, f"{GENERIC_CONTAINER}.lef")) as f:
        lef_text = f.read()
    lef = lef_pins(lef_text)

    errors: List[str] = []
    # The chip flow sees the container through its LEF: nothing of it outside the tile
    die = pya.DBox(0, 0, *tile_size(pdk, "1x1"))
    outside = [
        r
        for r in re.findall(r"RECT ([\d.-]+ [\d.-]+ [\d.-]+ [\d.-]+) ;", lef_text)
        if not pya.DBox(*map(float, r.split())).inside(die)
    ]
    if outside:
        errors.append(
            f"{GENERIC_CONTAINER}.lef: {len(outside)} shapes outside the tile, e.g. {outside[0]}"
        )
    (width, height), interface = template_interface(pdk)
    dbu = layout.dbu
    container_power = {net: pya.Region() for net in POWER_NETS}
    for net in POWER_NETS:
        for layer, box in lef.get(net, []):
            if layer == bridge:
                container_power[net].insert(pya.DBox(*box).to_itype(dbu))
    own = {
        layer: own_region(layout, top, gds_layer(pdk, layer), [slot_cell])
        for layer in [*t.edge_clearance, t.pin_via]
    }
    via = own[t.pin_via]
    for inst in top.each_inst():
        if inst.cell_index != slot_cell.cell_index():
            continue
        trans = inst.dcplx_trans
        tile_box = pya.DBox(0, 0, width, height).transformed(trans)
        where = f"slot at ({tile_box.left:.2f}, {tile_box.bottom:.2f})"
        outline = pya.Region(tile_box.to_itype(dbu))
        stripes = {net: pya.Region() for net in POWER_NETS}
        for name, _, r in interface:
            if name in stripes:
                stripes[name].insert(pya.DBox(*r).transformed(trans).to_itype(dbu))
        power = stripes["VPWR"] + stripes["VGND"]
        for name, region in own.items():
            stray = region & outline
            if name in (pin, t.pin_via):
                stray -= power
            if not stray.is_empty():
                errors.append(
                    f"{where}: container {name} inside the slot, around {stray.bbox().to_dtype(dbu)}"
                )
            if name in t.edge_clearance:
                d = round(t.edge_clearance[name] / dbu)
                near = region & (outline.sized(d) - outline)
                if not near.is_empty():
                    errors.append(
                        f"{where}: container {name} within {t.edge_clearance[name]} um of the slot, around {near.bbox().to_dtype(dbu)}"
                    )
        for net in POWER_NETS:
            other = "VGND" if net == "VPWR" else "VPWR"
            on_net = via & stripes[net]
            if (
                not (on_net - container_power[net]).is_empty()
                or not (on_net & container_power[other]).is_empty()
            ):
                errors.append(
                    f"{where}: {t.pin_via} in a {net} stripe not under {net} {bridge} only"
                )
            for stripe in stripes[net].each():
                if (via & pya.Region(stripe)).is_empty():
                    errors.append(
                        f"{where}: no {t.pin_via} on the {net} stripe {stripe.bbox().to_dtype(dbu)}"
                    )
    errors += [f"{FILLER}: {e}" for e in check_micro_tile(pdk, views, FILLER)]
    return errors


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "collect"))
    parser.add_argument("pdk")
    args = parser.parse_args()
    pdk = cast(TechName, args.pdk)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        if args.action == "prepare":
            print("\n".join(prepare(pdk)))
        else:
            print(collect(pdk))
    except MicroTileError as e:
        logging.error(e)
        sys.exit(1)
