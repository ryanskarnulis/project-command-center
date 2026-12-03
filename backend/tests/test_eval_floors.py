"""Every gated eval scenario has a floor.

The eval module only runs with ``PCC_AGENT_EVALS=1``, so a scenario whose name
is missing from ``_FLOORS`` would crash only on the GPU run, before taking a
single sample (#561). This reads the gate calls offline.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.test_agent_evals import _FLOORS


def _gated_untiered() -> set[str]:
    tree = ast.parse(Path(__file__).with_name("test_agent_evals.py").read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_gate"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and not any(k.arg == "tier" for k in node.keywords)
        ):
            names.add(node.args[0].value)
    return names


def test_every_gated_scenario_has_a_floor() -> None:
    gated = _gated_untiered()
    assert gated, "found no _gate calls"
    assert gated <= set(_FLOORS), sorted(gated - set(_FLOORS))
