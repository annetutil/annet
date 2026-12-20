from collections import OrderedDict as odict
from typing import Any

from annet.annlib.types import Op
from annet.rulebook import common
from annet.rulebook.common import DiffItem


# [NOCDEV-2180] After vrf was change we put ip config one more time
def binding_change(
    old: odict[str, Any], new: odict[str, Any], diff_pre: odict[str, Any], _pops: tuple[str, ...] = (Op.AFFECTED,)
) -> list[DiffItem]:
    ret = common.default_diff(old, new, diff_pre, _pops)
    vpn_changed = False
    for op, cmd, _, _ in ret:
        if op in {Op.ADDED, Op.REMOVED}:
            vpn_changed |= _is_vpn_cmd(cmd)
    if vpn_changed:
        for cmd in list(old.keys()):
            if not _is_vpn_cmd(cmd):
                del old[cmd]
        ret = common.default_diff(old, new, diff_pre, _pops)
    return ret


def _is_vpn_cmd(cmd: str) -> bool:
    return cmd.startswith("ip binding vpn-instance")


def link_mode_change(
    old: odict[str, Any], new: odict[str, Any], diff_pre: odict[str, Any], _pops: tuple[str, ...] = (Op.AFFECTED,)
) -> list[DiffItem]:
    """Comware resets the port on a mode change, including unchanged managed settings."""
    before = old.copy()
    detach = {}
    for port, target in new.items():
        current = old.get(port)
        if not current:
            continue
        modes = {row for row in target if row.startswith("port link-mode ")}
        if not modes:
            if not any(row.startswith("port link-mode ") for row in current):
                continue
            # An omitted mode does not request a reset, even when other settings change.
            before[port] = odict(
                (row, value) for row, value in current.items() if not row.startswith("port link-mode ")
            )
            continue
        if modes.issubset(current):
            continue
        # Treat every target setting as new. Still remove obsolete commands in the old mode.
        before[port] = odict((row, children) for row, children in current.items() if row not in target)
        for row in current:
            if row.startswith("port link-aggregation group ") and row in target:
                # The same number refers to different bridge and route aggregates.
                detach[port] = DiffItem(Op.REMOVED, row, [], diff_pre[port]["subtree"][row]["match"])

    result = common.default_diff(before, new, diff_pre, _pops)
    for item in result:
        if item.row in detach:
            item.children.insert(0, detach[item.row])
    return result
