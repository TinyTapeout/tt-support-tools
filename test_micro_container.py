import json
import os
from types import SimpleNamespace
from typing import Dict, List

import klayout.db as pya
import pytest
import yaml

import micro_container as mc
from project_info import ProjectInfo
from shuttle import micro_tile_index_entries
from tech import TechName, tech_map, tile_sizes

PDK: TechName = "sky130A"


def micro_project(name: str, sort_id: int):
    info = SimpleNamespace(
        top_module=name, title=f"Title {name}", author="Author", tiles="micro"
    )
    return SimpleNamespace(
        info=info,
        sort_id=sort_id,
        git_url=f"https://github.com/example/{name}",
        commit_id="0" * 40,
    )


def test_groups_in_submission_order():
    projects = [
        micro_project(f"tt_um_m{i}", sort_id)
        for i, sort_id in enumerate([50, 10, 40, 30, 20, 60])
    ]
    groups = mc.make_groups(projects)
    assert [[m.info.top_module for m in g] for g in groups] == [
        ["tt_um_m1", "tt_um_m4", "tt_um_m3", "tt_um_m2"],
        ["tt_um_m0", "tt_um_m5"],
    ]


def test_index_entries():
    container = SimpleNamespace(
        micro_tiles=[micro_project("tt_um_a", 1), micro_project("tt_um_b", 2)], pdk=PDK
    )
    info = {"macro": mc.group_name(0), "address": 37, "x": 1, "y": 4, "tiles": "1x1"}
    entries = micro_tile_index_entries(container, info)  # type: ignore[arg-type]
    slot = {"width": 70.38, "height": 51.68}
    assert entries[0] == {
        **info,
        "type": "group",
        "subtile_addr_bits": 2,
        "subtile_slots": [
            {"x": 0, "y": 0, **slot, "orientation": "N"},
            {"x": 90.62, "y": 0, **slot, "orientation": "FN"},
            {"x": 0, "y": 52.08, **slot, "orientation": "N"},
            {"x": 90.62, "y": 52.08, **slot, "orientation": "FN"},
        ],
    }
    assert [(e["macro"], e["address"], e["subtile_addr"]) for e in entries[1:]] == [
        ("tt_um_a", 37, 0),
        ("tt_um_b", 37, 1),
    ]
    assert {e["subtile_group"] for e in entries[1:]} == {mc.group_name(0)}


def test_group_project(tmp_path):
    members = [micro_project("tt_um_a", 7), micro_project("tt_um_b", 9)]
    group_dir = mc.write_group_project(str(tmp_path), 0, members, "x", "1" * 40)
    with open(os.path.join(group_dir, "info.yaml")) as f:
        info = ProjectInfo(yaml.safe_load(f), tile_sizes(PDK), is_micro_container=True)
    assert info.top_module == os.path.basename(group_dir) == mc.group_name(0)
    with open(os.path.join(group_dir, "docs", "info.md")) as f:
        assert f"| 3 | (empty: outputs low) | | `{mc.FILLER}` |" in f.read()

    os.makedirs(os.path.join(tmp_path, mc.group_name(1)))
    with pytest.raises(mc.MicroTileError, match="not a generated micro tile container"):
        mc.write_group_project(str(tmp_path), 1, members, "x", "1" * 40)
    mc.remove_groups(str(tmp_path))
    assert os.listdir(tmp_path) == [mc.group_name(1)]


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


def test_powered_netlist_connects_cells_and_micro_tiles():
    nl = (
        "module top (clk,\n    y);\n input clk;\n output y;\n\n"
        " cell_buf_1 _1_ (.A(clk),\n    .X(y));\n"
        " cell_buf_1 \\u_a.b[0]  (.A(clk));\n"
        " cell_fill_1 FILLER_0_1 ();\n"
        " ram_1kx8 ram (.CLK(clk));\n"
        " tile proj1 (.clk(clk));\n"
        "endmodule\n"
    )
    cells = {"cell_buf_1", "cell_fill_1"}
    assert mc.powered_netlist(nl, {"top", "tile"}, cells, ["VDD"], ["VSS"]) == (
        "module top (VPWR, VGND,\n    clk,\n    y);\n inout VPWR;\n inout VGND;\n"
        " input clk;\n output y;\n\n"
        " cell_buf_1 _1_ (.VDD(VPWR), .VSS(VGND), .A(clk),\n    .X(y));\n"
        " cell_buf_1 \\u_a.b[0]  (.VDD(VPWR), .VSS(VGND), .A(clk));\n"
        " cell_fill_1 FILLER_0_1 (.VDD(VPWR), .VSS(VGND));\n"
        " ram_1kx8 ram (.CLK(clk));\n"
        " tile proj1 (.VPWR(VPWR), .VGND(VGND), .clk(clk));\n"
        "endmodule\n"
    )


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


def keep_first_power_labels(layout, top):
    """Erase the power labels of all but the first VPWR and VGND stripes, as KLayout's
    streamout does on IHP."""
    stripes = mc.micro_tile_interface(PDK).stripes
    labels = top.shapes(
        layout.find_layer(*mc.gds_layer(PDK, mc.pin_layer(PDK), "label"))
    )
    first = [pya.DBox(*stripes["VPWR"][0]), pya.DBox(*stripes["VGND"][0])]
    for shape in list(labels.each(pya.Shapes.STexts)):
        p = pya.DPoint(shape.dtext.x, shape.dtext.y)
        if shape.text_string in stripes and not any(b.contains(p) for b in first):
            labels.erase(shape)


def tie_stripes(layout, top, stripes, touching=False):
    """A vertical power stripe across `stripes` and a via onto each of them; with
    `touching`, the vias onto all but the first only touch their stripe's edge."""
    t = mc.MICRO_CONTAINER_TECH[PDK]
    vertical = str(tech_map[PDK].micro_librelane_config["PDN_VERTICAL_LAYER"])
    x = stripes[0][0] + 1
    top.shapes(layout.layer(*mc.gds_layer(PDK, vertical))).insert(
        pya.DBox(x, min(s[1] for s in stripes), x + 0.5, max(s[3] for s in stripes))
    )
    for index, stripe in enumerate(stripes):
        if touching and index:
            box = pya.DBox(x + 0.15, stripe[1] - 0.2, x + 0.35, stripe[1])
        else:
            c = pya.DPoint(x + 0.25, (stripe[1] + stripe[3]) / 2)
            box = pya.DBox(c, c).enlarged(0.1)
        top.shapes(layout.layer(*mc.gds_layer(PDK, t.stripe_via))).insert(box)


def test_power_stripe_labeled_through_the_vertical_stripes(tmp_path):
    """KLayout's streamout labels one stripe per net on IHP: an unlabeled stripe is fine
    where the vertical power stripes tie it to a labeled one."""
    stripes = mc.micro_tile_interface(PDK).stripes

    def edit(layout, top):
        keep_first_power_labels(layout, top)
        tie_stripes(layout, top, stripes["VPWR"])

    tile_dir = edited_tile(tmp_path, edit_layout=edit)
    errors = mc.check_micro_tile(PDK, tile_dir, mc.FILLER)
    assert [e.split(" port")[0] for e in errors] == ["VGND"] * (
        len(stripes["VGND"]) - 1
    )
    assert errors[0].endswith("labeled with no power net in the layout")


def test_power_stripe_tied_to_the_other_net_is_rejected(tmp_path):
    stripes = mc.micro_tile_interface(PDK).stripes
    both = sorted(stripes["VPWR"] + stripes["VGND"], key=lambda s: s[1])

    def edit(layout, top):
        keep_first_power_labels(layout, top)
        tie_stripes(layout, top, both)

    tile_dir = edited_tile(tmp_path, edit_layout=edit)
    errors = mc.check_micro_tile(PDK, tile_dir, mc.FILLER)
    assert len(errors) == len(both)
    assert all(e.endswith("labeled VPWR, VGND in the layout") for e in errors)


def test_power_stripe_only_touching_a_via_is_not_tied(tmp_path):
    stripes = mc.micro_tile_interface(PDK).stripes

    def edit(layout, top):
        keep_first_power_labels(layout, top)
        tie_stripes(layout, top, stripes["VPWR"], touching=True)

    tile_dir = edited_tile(tmp_path, edit_layout=edit)
    errors = mc.check_micro_tile(PDK, tile_dir, mc.FILLER)
    unlabeled = ["VPWR"] * (len(stripes["VPWR"]) - 1) + ["VGND"] * (
        len(stripes["VGND"]) - 1
    )
    assert sorted(e.split(" port")[0] for e in errors) == sorted(unlabeled)
    assert all(e.endswith("labeled with no power net in the layout") for e in errors)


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


def test_assemble(tmp_path):
    views = write_synthetic_views(str(tmp_path / "views"))
    tile_dir = str(tmp_path / "tile")
    os.makedirs(tile_dir)
    write_interface_tile(tile_dir, "tt_um_example")
    top = mc.group_name(0)
    out = str(tmp_path / "out")
    mc.assemble(PDK, top, out, [(tile_dir, "tt_um_example")], views)

    layout = pya.Layout()
    layout.read(os.path.join(out, f"{top}.oas"))
    assert (
        layout.cell(mc.PLACEHOLDER) is None
        and layout.cell(mc.GENERIC_CONTAINER) is None
    )
    top_cell = layout.cell(top)
    instances = sorted(top_cell.each_inst(), key=lambda i: i.cell.name)
    assert [i.cell.name for i in instances] == ["tt_um_example"] + [mc.FILLER] * 3
    # The container's pin layer metal in a slot: the jumpers' pins and the power vias
    (width, height), interface = mc.template_interface(PDK)
    tiles = [layout.cell(mc.FILLER), layout.cell("tt_um_example")]
    metal = mc.own_region(layout, top_cell, mc.gds_layer(PDK, mc.pin_layer(PDK)), tiles)
    expected = pya.Region()
    for _, _, r in interface:
        expected.insert(pya.DBox(*r).to_itype(layout.dbu))
    for inst in instances:
        tile = pya.Region(pya.DBox(0, 0, width, height).to_itype(layout.dbu))
        stray = (metal & tile.transformed(inst.cplx_trans)) - expected.transformed(
            inst.cplx_trans
        )
        assert stray.is_empty()

    with open(os.path.join(out, f"{top}.v")) as f:
        netlist = f.read()
    assert f"module {top} " in netlist
    assert [
        f" {m} proj{i}" in netlist
        for i, m in enumerate(["tt_um_example"] + [mc.FILLER] * 3, 1)
    ] == [True] * 4
    with open(os.path.join(out, f"{top}.lef")) as f:
        assert f"MACRO {top}\n" in f.read()
    assert sorted(os.listdir(out)) == sorted(
        [f"{top}.oas", f"{top}.lef", f"{top}.v", f"{mc.FILLER}.v", "pdk.json"]
    )


def test_read_layout_into_shares_standard_cells_and_keeps_arrays(tmp_path):
    """An identical standard cell is shared and another cell of the same name renamed;
    instance arrays (a row of tap cells) stay whole."""
    tap, decap = "sky130_fd_sc_hd__tapvpwrvgnd_1", "decap"

    def cells(layout: pya.Layout, decap_width: int):
        layer = layout.layer(*mc.gds_layer(PDK, "met1"))
        layout.create_cell(tap).shapes(layer).insert(pya.Box(0, 0, 100, 100))
        layout.create_cell(decap).shapes(layer).insert(pya.Box(0, 0, decap_width, 100))

    container = pya.Layout()
    cells(container, 200)
    src = pya.Layout()
    cells(src, 300)
    top = src.create_cell("tt_um_example")
    row = pya.Vector(1000, 0), pya.Vector(0, 1000), 20, 1
    top.insert(pya.CellInstArray(src.cell(tap).cell_index(), pya.Trans(), *row))
    top.insert(pya.CellInstArray(src.cell(decap).cell_index(), pya.Trans(0, 500)))
    path = str(tmp_path / "tt_um_example.oas")
    src.write(path)

    cell = mc.read_layout_into(PDK, container, path, "tt_um_example")
    assert sorted(c.name for c in container.each_cell()) == sorted(
        [tap, decap, f"{decap}__tt_um_example", "tt_um_example"]
    )
    metal = pya.Region(
        cell.begin_shapes_rec(container.layer(*mc.gds_layer(PDK, "met1")))
    )
    assert metal.area() == 20 * 100 * 100 + 300 * 100


def test_assemble_rejects_a_container_with_moved_slots(tmp_path):
    def move_slot(layout, top):
        inst = next(top.each_inst())
        inst.transform(pya.DTrans(0.01, 0))

    views = write_synthetic_views(str(tmp_path / "views"), move_slot)
    with pytest.raises(mc.MicroTileError, match="no slot has its micro tile at"):
        mc.assemble(PDK, mc.group_name(0), str(tmp_path / "out"), [], views)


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
