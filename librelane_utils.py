import json
import typing

import klayout.db as pya

from project_info import MICRO_TILE_SIZE
from tech import Tech, TechName, tech_map, tile_sizes


def librelane_user_config(
    pdk: TechName,
    tiles: str,
    top_module: str,
    verilog_files: typing.List[str],
    tech_dir: str,
) -> typing.Dict[str, typing.Any]:
    """What the tools add to a project's src/config.json for LibreLane. tech_dir: the
    path of tech/<pdk> as LibreLane sees it."""
    tech = tech_map[pdk]
    config: typing.Dict[str, typing.Any] = {
        "DESIGN_NAME": top_module,
        "VERILOG_FILES": verilog_files,
        "DIE_AREA": tile_sizes(pdk)[tiles],
        "FP_DEF_TEMPLATE": f"{tech_dir}/def/tt_block_{tiles}_{tech.def_suffix}.def",
        "VDD_PIN": "VPWR",
        "GND_PIN": "VGND",
        "RT_MAX_LAYER": tech.project_top_metal_layer,
    }
    config.update(tech.librelane_config)
    if tiles == MICRO_TILE_SIZE:
        config.update(tech.micro_librelane_config)
    return config


def write_oas(gds_file: str, oas_file: str, pdk: TechName):
    layout = pya.Layout()
    layout.read(gds_file)
    layout.set_property("TT_PDK", pdk)
    layout.write(oas_file)


def write_pdk_json(tech: Tech, resolved: dict, path: str):
    """pdk.json of a LibreLane run, from its resolved.json."""
    pdk_version_info = tech.read_pdk_version(resolved["PDK_ROOT"])
    with open(path, "w") as f:
        pdk_json = {
            "FLOW_NAME": "LibreLane",
            "FLOW_VERSION": resolved["meta"]["librelane_version"],
            "PDK": resolved["PDK"],
            "PDK_SOURCE": pdk_version_info["source"],
            "PDK_VERSION": pdk_version_info["version"],
        }
        json.dump(pdk_json, f, indent=2)
