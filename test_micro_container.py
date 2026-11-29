import json
import os
from typing import Dict, List

import klayout.db as pya
import pytest

import micro_container as mc
from tech import TechName, tech_map, tile_sizes

PDK: TechName = "sky130A"


def test_prepare(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "BUILD_DIR", str(tmp_path))
    container_config, filler_config = mc.prepare(PDK)
    with open(container_config) as f:
        container = json.load(f)
    with open(filler_config) as f:
        filler = json.load(f)
    assert container["DIE_AREA"] == tile_sizes(PDK)["1x1"]
    assert container["MACROS"] == mc.container_config(PDK)["MACROS"]
    assert "pdk::sky130A" in container
    assert filler["DIE_AREA"] == tile_sizes(PDK)["micro"]
    for key, value in tech_map[PDK].micro_librelane_config.items():
        assert filler[key] == value
    slot = container["MACROS"][mc.PLACEHOLDER]
    for config, paths in (
        (container_config, container["VERILOG_FILES"] + slot["lef"] + slot["gds"]),
        (filler_config, filler["VERILOG_FILES"]),
    ):
        for path in paths:
            path = os.path.join(os.path.dirname(config), path.replace("dir::", ""))
            assert os.path.exists(path)


# --- Views like the ones collect() writes, without LibreLane -------------------------


def write_interface_tile(out_dir: str, macro: str = mc.FILLER):
    """A micro tile that is just its interface, drawn and labeled (like the filler)."""
    width, height, pins, stripes = mc.micro_tile_interface(PDK)
    pin_layer = mc.pin_layer(PDK)

    def rect(r) -> str:
        return "RECT " + " ".join(f"{v:.3f}" for v in r) + " ;"

    lef = ["VERSION 5.7 ;", f"MACRO {macro}", f"  SIZE {width:.3f} BY {height:.3f} ;"]
    ports = [(name, layer, [r]) for name, _, layer, r in pins]
    ports += [(net, pin_layer, stripes[net]) for net in stripes]
    for name, layer, boxes in ports:
        lef += [f"  PIN {name}"]
        for r in boxes:
            lef += [
                "    PORT",
                f"      LAYER {layer} ;",
                f"        {rect(r)}",
                "    END",
            ]
        lef += [f"  END {name}"]
    lef += [f"END {macro}", "END LIBRARY", ""]
    with open(os.path.join(out_dir, f"{macro}.lef"), "w") as f:
        f.write("\n".join(lef))

    layout = pya.Layout()
    cell = layout.create_cell(macro)
    cell.shapes(layout.layer(*tech_map[PDK].prboundary_layer)).insert(
        pya.DBox(0, 0, width, height)
    )
    mc.draw_interface(PDK, layout, cell)
    layout.write(os.path.join(out_dir, f"{macro}.oas"))
    with open(os.path.join(out_dir, f"{macro}.v"), "w") as f:
        f.write(f"module {macro} ();\nendmodule\n")


def write_synthetic_views(views: str, edit_layout=None):
    """A generic container like the hardened one where the guarantees are concerned:
    the placeholder in the slots, vertical power stripes on the bridge layer in the
    LEF, power vias where they cross the micro tile stripes of their net; a filler."""
    os.makedirs(views, exist_ok=True)
    t = mc.MICRO_CONTAINER_TECH[PDK]
    bridge = tech_map[PDK].project_top_metal_layer
    die_width, die_height = mc.tile_size(PDK, "1x1")
    width = mc.tile_size(PDK, "micro")[0]
    placeholder = os.path.join(views, "placeholder")
    mc.write_placeholder(PDK, placeholder)
    layout = pya.Layout()
    layout.read(os.path.join(placeholder, f"{mc.PLACEHOLDER}.gds"))
    top = layout.create_cell(mc.GENERIC_CONTAINER)
    via = top.shapes(layout.layer(*mc.gds_layer(PDK, t.pin_via)))
    container_stripes: Dict[str, List[pya.DBox]] = {net: [] for net in mc.POWER_NETS}
    for left in (0, die_width - width):
        for net, x in zip(mc.POWER_NETS, (left + width / 3, left + 2 * width / 3)):
            box = pya.DBox(x - 0.8, 0, x + 0.8, die_height)
            top.shapes(layout.layer(*mc.gds_layer(PDK, bridge))).insert(box)
            container_stripes[net].append(box)
    _, interface = mc.template_interface(PDK)
    for slot in range(mc.GROUP_SIZE):
        trans = mc.slot_trans(PDK, slot)
        top.insert(pya.DCellInstArray(layout.cell(mc.PLACEHOLDER).cell_index(), trans))
        for name, _, r in interface:
            for bar in container_stripes.get(name, []):
                stripe = pya.DBox(*r).transformed(trans)
                if bar.left >= stripe.left and bar.right <= stripe.right:
                    c = pya.DPoint(bar.center().x, stripe.center().y)
                    via.insert(pya.DBox(c, c).enlarged(t.via_size / 2))
    if edit_layout is not None:
        edit_layout(layout, top)
    layout.write(os.path.join(views, f"{mc.GENERIC_CONTAINER}.oas"))

    lef = [
        f"MACRO {mc.GENERIC_CONTAINER}",
        f"  SIZE {die_width:.3f} BY {die_height:.3f} ;",
    ]
    for net, boxes in container_stripes.items():
        lef += [f"  PIN {net}", "    PORT", f"      LAYER {bridge} ;"]
        lef += [
            f"        RECT {b.left:.3f} {b.bottom:.3f} {b.right:.3f} {b.top:.3f} ;"
            for b in boxes
        ]
        lef += ["    END", f"  END {net}"]
    lef += [f"END {mc.GENERIC_CONTAINER}", ""]
    with open(os.path.join(views, f"{mc.GENERIC_CONTAINER}.lef"), "w") as f:
        f.write("\n".join(lef))
    instances = "\n".join(f" {mc.PLACEHOLDER} proj{i} ();" for i in range(1, 5))
    with open(os.path.join(views, f"{mc.GENERIC_CONTAINER}.v"), "w") as f:
        f.write(f"module {mc.GENERIC_CONTAINER} ();\n{instances}\nendmodule\n")
    write_interface_tile(views)
    with open(os.path.join(views, "pdk.json"), "w") as f:
        json.dump({"PDK": PDK}, f)
    return views


def test_synthetic_views_pass(tmp_path):
    assert mc.check_views(PDK, write_synthetic_views(str(tmp_path))) == []


def test_views_with_container_metal_in_a_slot_fail(tmp_path):
    t = mc.MICRO_CONTAINER_TECH[PDK]
    width = mc.tile_size(PDK, "micro")[0]

    def edit(layout, top):
        # met2 in slot 0, met1 within edge_clearance of it, a via off the power stripes
        top.shapes(layout.layer(*mc.gds_layer(PDK, "met2"))).insert(
            pya.DBox(30, 30, 31, 31)
        )
        top.shapes(layout.layer(*mc.gds_layer(PDK, "met1"))).insert(
            pya.DBox(width + 0.1, 40, width + 0.5, 41)
        )
        top.shapes(layout.layer(*mc.gds_layer(PDK, t.pin_via))).insert(
            pya.DBox(20, 25, 20.2, 25.2)
        )

    errors = mc.check_views(PDK, write_synthetic_views(str(tmp_path), edit))
    assert [e.split(", around")[0] for e in errors] == [
        f"slot at (0.00, 0.00): container met1 within {t.edge_clearance['met1']} um of the slot",
        "slot at (0.00, 0.00): container met2 inside the slot",
        f"slot at (0.00, 0.00): container {t.pin_via} inside the slot",
    ]


def test_views_with_a_power_stripe_without_vias_fail(tmp_path):
    t = mc.MICRO_CONTAINER_TECH[PDK]
    stripe = mc.micro_tile_interface(PDK).stripes["VPWR"][0]

    def edit(layout, top):
        via = top.shapes(layout.find_layer(*mc.gds_layer(PDK, t.pin_via)))
        for shape in list(via.each()):
            if pya.DBox(*stripe).contains(shape.dbox.center()):
                via.erase(shape)

    errors = mc.check_views(PDK, write_synthetic_views(str(tmp_path), edit))
    assert len(errors) == 1
    assert errors[0].startswith(f"slot at (0.00, 0.00): no {t.pin_via} on the VPWR")


def test_views_with_lef_shapes_outside_the_tile_fail(tmp_path):
    views = write_synthetic_views(str(tmp_path))
    path = os.path.join(views, f"{mc.GENERIC_CONTAINER}.lef")
    with open(path) as f:
        lef = f.read()
    end = f"END {mc.GENERIC_CONTAINER}\n"
    obs = "  OBS\n      LAYER met3 ;\n        RECT 802.940 133.930 803.540 134.310 ;\n  END\n"
    with open(path, "w") as f:
        f.write(lef.replace(end, obs + end))
    assert mc.check_views(PDK, views) == [
        f"{mc.GENERIC_CONTAINER}.lef: 1 shapes outside the tile, e.g. 802.940 133.930 803.540 134.310"
    ]


def test_lef_inside_macro_drops_shapes_outside():
    lef = (
        "MACRO a\n  SIZE 10.000 BY 5.000 ;\n  OBS\n      LAYER met3 ;\n"
        "        RECT 1.000 1.000 2.000 2.000 ;\n        RECT 20.000 1.000 21.000 2.000 ;\n"
        "      LAYER met4 ;\n        RECT 20.000 1.000 21.000 2.000 ;\n  END\nEND a\n"
    )
    assert mc.lef_inside_macro(lef) == (
        "MACRO a\n  SIZE 10.000 BY 5.000 ;\n  OBS\n      LAYER met3 ;\n"
        "        RECT 1.000 1.000 2.000 2.000 ;\n  END\nEND a\n"
    )


def edited_tile(tmp_path, lef_edit=None, edit_layout=None) -> str:
    """The interface tile with its LEF and its layout edited."""
    tile_dir = os.path.join(tmp_path, "tile")
    os.makedirs(tile_dir, exist_ok=True)
    write_interface_tile(tile_dir)
    if lef_edit is not None:
        with open(os.path.join(tile_dir, f"{mc.FILLER}.lef")) as f:
            lef = lef_edit(f.read())
        with open(os.path.join(tile_dir, f"{mc.FILLER}.lef"), "w") as f:
            f.write(lef)
    layout = pya.Layout()
    layout.read(os.path.join(tile_dir, f"{mc.FILLER}.oas"))
    if edit_layout is not None:
        edit_layout(layout, layout.cell(mc.FILLER))
    layout.write(os.path.join(tile_dir, f"{mc.FILLER}.oas"))
    return tile_dir


def test_interface_tile_with_metal_up_to_the_outline_fits(tmp_path):
    """No keep-out inside a micro tile: metal next to a pin and at the edges is fine."""
    width, height, pins, _ = mc.micro_tile_interface(PDK)
    x1, y1, x2, y2 = pins[0].box

    def add_metal(layout, top):
        metal = top.shapes(layout.find_layer(*mc.gds_layer(PDK, mc.pin_layer(PDK))))
        metal.insert(pya.DBox(x1 - 5, y2 + 0.3, width, y2 + 1.3))
        metal.insert(pya.DBox(0, height - 1, 1, height))

    tile_dir = edited_tile(tmp_path, edit_layout=add_metal)
    assert mc.check_micro_tile(PDK, tile_dir, mc.FILLER) == []


def test_interface_check_rejects_moved_pins(tmp_path):
    r = mc.micro_tile_interface(PDK).pins[0].box
    old = f"RECT {r[0]:.3f} {r[1]:.3f}"

    def move_pin(lef: str) -> str:
        assert old in lef
        return lef.replace(old, f"RECT {r[0]:.3f} {r[1] + 0.01:.3f}")

    tile_dir = edited_tile(tmp_path, lef_edit=move_pin)
    assert mc.check_micro_tile(PDK, tile_dir, mc.FILLER) == [
        "pins or power stripes are not at the micro tile template positions"
    ]


def test_power_labels_swapped_in_the_layout_are_rejected(tmp_path):
    """LVS of the container would catch VPWR vias on VGND metal, but not VGND vias on
    metal that is not VGND: Magic joins the grounds through the substrate."""

    def swap_labels(layout, top):
        labels = top.shapes(
            layout.find_layer(*mc.gds_layer(PDK, mc.pin_layer(PDK), "label"))
        )
        for shape in list(labels.each(pya.Shapes.STexts)):
            swapped = {"VPWR": "VGND", "VGND": "VPWR"}.get(shape.text_string)
            if swapped is not None:
                shape.text_string = swapped

    tile_dir = edited_tile(tmp_path, edit_layout=swap_labels)
    errors = mc.check_micro_tile(PDK, tile_dir, mc.FILLER)
    stripes = mc.micro_tile_interface(PDK).stripes
    assert len(errors) == len(stripes["VPWR"]) + len(stripes["VGND"])
    assert errors[0].startswith("VPWR port")
    assert errors[0].endswith("labeled VGND in the layout")


def test_power_port_without_metal_is_rejected(tmp_path):
    x1, y1, _, y2 = mc.micro_tile_interface(PDK).stripes["VGND"][-1]

    def cut_stripe(layout, top):
        metal = top.shapes(layout.find_layer(*mc.gds_layer(PDK, mc.pin_layer(PDK))))
        cut = pya.DBox(x1 + 20, y1 - 1, x1 + 22, y2 + 1).to_itype(layout.dbu)
        kept = pya.Region(metal) - pya.Region(cut)
        metal.clear()
        metal.insert(kept)

    tile_dir = edited_tile(tmp_path, edit_layout=cut_stripe)
    errors = mc.check_micro_tile(PDK, tile_dir, mc.FILLER)
    assert len(errors) == 1
    assert errors[0].startswith("VGND port") and "is not all" in errors[0]


def write_fake_runs(tmp_path):
    """LibreLane runs of the generic container and the filler, as collect() finds them
    in the build directory, that end with the synthetic views."""
    views = write_synthetic_views(str(tmp_path / "synthetic"))
    pdk_root = tmp_path / "pdk"
    os.makedirs(pdk_root / PDK)
    (pdk_root / PDK / "SOURCES").write_text("open_pdks 0123abcd\n")
    netlist = tech_map[PDK].netlist_type
    for macro in mc.HARDENED_MACROS:
        final = os.path.join(mc.build_dir(PDK), macro, "src", "runs", "RUN_1", "final")
        for kind in ("gds", "lef", netlist):
            os.makedirs(os.path.join(final, kind))
        with open(os.path.join(final, "metrics.json"), "w") as f:
            json.dump({k: 0 for k in mc.SIGNOFF_METRICS}, f)
        layout = pya.Layout()
        layout.read(os.path.join(views, f"{macro}.oas"))
        layout.write(os.path.join(final, "gds", f"{macro}.gds"))
        for src, dst in (
            (f"{macro}.lef", f"lef/{macro}.lef"),
            (f"{macro}.v", f"{netlist}/{macro}.{netlist}.v"),
        ):
            with open(os.path.join(views, src)) as a:
                with open(os.path.join(final, dst), "w") as b:
                    b.write(a.read())
        with open(os.path.join(os.path.dirname(final), "resolved.json"), "w") as f:
            resolved = {"PDK": PDK, "PDK_ROOT": str(pdk_root)}
            json.dump({**resolved, "meta": {"librelane_version": "3.0.14"}}, f)


def test_collect(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "BUILD_DIR", str(tmp_path / "build"))
    write_fake_runs(tmp_path)
    views = mc.collect(PDK)
    with open(os.path.join(views, "pdk.json")) as f:
        built = json.load(f)
    assert (built["FLOW_VERSION"], built["PDK_VERSION"]) == ("3.0.14", "0123abcd")
    assert sorted(os.listdir(views)) == sorted(
        [f"{m}.{ext}" for m in mc.HARDENED_MACROS for ext in ("oas", "lef", "v")]
        + ["pdk.json"]
    )


def test_collect_needs_clean_signoff(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "BUILD_DIR", str(tmp_path / "build"))
    write_fake_runs(tmp_path)
    metrics = os.path.join(
        mc.last_run(PDK, mc.GENERIC_CONTAINER), "final", "metrics.json"
    )
    with open(metrics, "w") as f:
        json.dump(
            {**{k: 0 for k in mc.SIGNOFF_METRICS}, "timing__hold_vio__count": 3}, f
        )
    with pytest.raises(mc.MicroTileError, match="timing__hold_vio__count 3"):
        mc.collect(PDK)


def test_jumpers_copy_the_pins_inside_the_slot():
    """Inside the micro tile outline a jumper is exactly its pin; within edge_clearance
    of the outline it is as tall as the pin; everything else of it is further away."""
    t = mc.MICRO_CONTAINER_TECH[PDK]
    pin_layer = mc.pin_layer(PDK)
    clearance = t.edge_clearance[pin_layer]
    width, height, pins, _ = mc.micro_tile_interface(PDK)
    dbu = 0.001
    outline = pya.Region(pya.DBox(0, 0, width, height).to_itype(dbu))
    for _, _, _, r in pins:
        metal = pya.Region()
        for layer, box in mc.jumper(PDK, r)[1]:
            if layer == pin_layer:
                metal.insert(pya.DBox(*box).to_itype(dbu))
            else:
                assert box[0] >= width + clearance - 1e-9
        metal.merge()
        pin = pya.Region(pya.DBox(*r).to_itype(dbu))
        assert ((metal & outline) ^ pin).is_empty()
        near = metal & (outline.sized(round(clearance / dbu)) - outline)
        extension = pya.DBox(r[2], r[1], r[2] + clearance, r[3])
        assert (near ^ pya.Region(extension.to_itype(dbu))).is_empty()
