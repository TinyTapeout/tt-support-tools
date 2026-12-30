import json
import os
from unittest.mock import MagicMock

from project import Project


def _make_stub_project(src_dir: str) -> Project:
    proj = Project.__new__(Project)
    proj.src_dir = src_dir
    proj.sources = ["top.v"]
    proj.is_user_project = True
    proj.is_chip_rom = lambda: False
    proj.get_macro_name = lambda: "tt_um_test"
    proj.info = MagicMock(is_micro=False, is_analog=False, uses_vapwr=False)
    return proj


def test_get_verilog_include_flags_missing_config(tmp_path):
    proj = _make_stub_project(str(tmp_path))
    assert proj.get_verilog_include_flags() == ""


def test_get_verilog_include_flags_resolves_dir_prefix(tmp_path):
    (tmp_path / "config.json").write_text(
        json.dumps({"VERILOG_INCLUDE_DIRS": ["dir::sub/inc", "rtl/defs"]}),
        encoding="utf-8",
    )
    proj = _make_stub_project(str(tmp_path))
    flags = proj.get_verilog_include_flags()
    expected_1 = f"-I{os.path.join(str(tmp_path), 'sub/inc')}"
    expected_2 = f"-I{os.path.join(str(tmp_path), 'rtl/defs')}"
    assert flags == f"{expected_1} {expected_2}"


def test_check_ports_passes_include_flags_to_yosys(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text(
        json.dumps({"VERILOG_INCLUDE_DIRS": ["dir::inc"]}),
        encoding="utf-8",
    )
    proj = _make_stub_project(str(tmp_path))
    commands = []

    def fake_run_yosys(cmd, no_output=False):
        commands.append(cmd)
        ports_data = {
            "modules": {
                "tt_um_test": {
                    "ports": {
                        "clk": {"direction": "input", "bits": [1]},
                        "ena": {"direction": "input", "bits": [1]},
                        "rst_n": {"direction": "input", "bits": [1]},
                        "ui_in": {"direction": "input", "bits": list(range(8))},
                        "uio_in": {"direction": "input", "bits": list(range(8))},
                        "uio_oe": {"direction": "output", "bits": list(range(8))},
                        "uio_out": {"direction": "output", "bits": list(range(8))},
                        "uo_out": {"direction": "output", "bits": list(range(8))},
                    }
                }
            }
        }
        with open("ports.json", "w", encoding="utf-8") as fh:
            json.dump(ports_data, fh)
        return MagicMock(returncode=0)

    monkeypatch.chdir(tmp_path)
    proj.run_yosys = fake_run_yosys
    proj.check_ports()

    assert len(commands) == 1
    expected_inc = f"-I{os.path.join(str(tmp_path), 'inc')}"
    assert expected_inc in commands[0]
