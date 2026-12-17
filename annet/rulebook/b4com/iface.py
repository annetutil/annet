import re
from collections import OrderedDict
from typing import Any

from annet.annlib.netdev.views.hardware import HardwareView
from annet.annlib.rulebook.common import DiffItem
from annet.annlib.types import Op
from annet.rulebook import common
from annet.rulebook.b4com.vlans import (
    begin_patch,
    collapse_b4com_vlans,
    collect_deleted_vlans,
    expand_b4com_vlans,
    get_deleted_vlans,
)


def sflow(rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any) -> common.LogicResult:
    if diff[Op.REMOVED]:
        row = diff[Op.REMOVED][0]["row"]
        if "enable" in row:
            yield (False, "no sflow enable", None)
            return
        if "ingress" in row:
            yield (False, "no sflow sampling-rate direction ingress", None)
            yield (True, "commit", None)
            return
        if "egress" in row:
            yield (False, "no sflow sampling-rate direction egress", None)
            yield (True, "commit", None)
            return
        if "poll-interval" in row:
            yield (False, "no sflow poll-interval", None)
            return
    if diff[Op.ADDED]:
        row = diff[Op.ADDED][0]["row"]
        if "sampling-rate" in row:
            yield (True, "sflow enable", None)
    yield from common.default(rule, key, diff, **kwargs)


def ignore_remove(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    """L2 child undos are covered by ``no switchport`` from port/VLAN logic."""
    if diff[Op.REMOVED] and not diff[Op.ADDED]:
        return
    yield from common.default(rule, key, diff, **kwargs)


def switchport_l3(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    root_pre: dict[str, Any] | None = None,
    **kwargs: Any,
) -> common.LogicResult:
    """CS4100/CS6100: leave L2 even when no explicit VLAN rows exist."""
    if diff[Op.REMOVED] and not diff[Op.ADDED]:
        if _l2_still_present(root_pre) or _l2_teardown_elsewhere(root_pre):
            return
        yield (False, "no switchport", None)
        return
    yield from common.default(rule, key, diff, root_pre=root_pre, **kwargs)


def switchport_l2(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    """CS2148P: L2 (``switchport``) is the device default.

    Matches both ``switchport`` and ``no switchport`` (key is empty for both,
    so they land in the same diff item):

    - bare ``switchport`` added without removing ``no switchport`` is redundant;
    - ``no switchport`` removed: emit ``switchport`` only when the port really
      moves to L2 (sibling L2 rows in the target); a modeless target keeps
      the port L3;
    - bare ``switchport`` removed: the port moves to L3 — emit ``no switchport``.
    """
    if diff[Op.ADDED] and not diff[Op.REMOVED]:
        return
    if diff[Op.REMOVED]:
        removed = diff[Op.REMOVED][0]["row"]
        if removed == "no switchport":
            if _l2_still_present(kwargs.get("root_pre")):
                # direct=True: switchport sorts into the add queue, after all
                # removals (no ip address / no ipv6 address) and before the
                # other L2 rows
                yield (True, "switchport", None)
            return
        yield (False, "no switchport", None)
        return
    yield from common.default(rule, key, diff, **kwargs)


def switchport_mode(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    """CS2100: ``switchport mode`` removal without replacement means L3.

    Emit ``no switchport``. If access/trunk vlan lines are also being removed,
    those logics own the teardown — stay quiet to avoid a duplicate.
    """
    if diff[Op.ADDED]:
        yield (True, diff[Op.ADDED][0]["row"], None)
        return

    if diff[Op.REMOVED]:
        # mode change under another key (access <-> trunk)
        for other_key, other_diff in kwargs.get("rule_pre", {}).get("items", {}).items():
            if other_key != key and other_diff.get(Op.ADDED):
                return
        if _l2_still_present(kwargs.get("root_pre")):
            return
        if _l2_teardown_elsewhere(kwargs.get("root_pre")):
            return
        yield (False, "no switchport", None)
        return

    yield from common.default(rule, key, diff, **kwargs)


def access_vlan(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, hw: HardwareView | None = None, **kwargs: Any
) -> common.LogicResult:
    """Access vlan patch logic.

    - Change vlan N -> M: apply the new line over the old (no remove).
    - Remove access vlan entirely (port leaves L2): ``no switchport``.
    - If the access VID is deleted from vlan database in the same patch, skip
      the port teardown — the device clears it with ``no vlan``.
    """
    if diff[Op.ADDED]:
        yield (True, diff[Op.ADDED][0]["row"], None)
        return

    if diff[Op.REMOVED]:
        # vlan change under another key (rule is ``switchport access vlan *``)
        for other_key, other_diff in kwargs.get("rule_pre", {}).get("items", {}).items():
            if other_key != key and other_diff.get(Op.ADDED):
                return
        # access -> trunk (or other L2 stays): do not tear down switchport
        if _l2_still_present(kwargs.get("root_pre")):
            return
        # VID gone from vlan database — port is cleaned by ``no vlan``
        try:
            vid = int(key[0])
        except (TypeError, ValueError, IndexError):
            vid = None
        if vid is not None and vid in get_deleted_vlans():
            return
        yield (False, "no switchport", None)
        return

    yield from common.default(rule, key, diff, **kwargs)


def mtu(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    root_pre: dict[str, Any] | None = None,
    **kwargs: Any,
) -> common.LogicResult:
    """Reapply generated MTU after an L2/L3 transition resets it."""
    was_l2 = _has_l2_config(root_pre, (Op.REMOVED, Op.UNCHANGED))
    will_be_l2 = _has_l2_config(root_pre, (Op.ADDED, Op.UNCHANGED))
    if was_l2 != will_be_l2 and diff[Op.UNCHANGED]:
        for action in diff[Op.UNCHANGED]:
            yield (True, action["row"], action["children"])
        return
    yield from common.default(rule, key, diff, root_pre=root_pre, **kwargs)


def _l2_still_present(root_pre: dict[str, Any] | None) -> bool:
    """True if sibling interface rules keep the port in L2."""
    return _has_l2_config(root_pre, (Op.ADDED, Op.UNCHANGED))


def _is_l2_row(row: str) -> bool:
    """True if the row keeps the port in L2."""
    return (
        row == "switchport"
        or row.startswith("switchport mode")
        or row.startswith("bridge-group")
        or "trunk allowed vlan" in row
        or row.startswith("switchport access vlan")
    )


def _has_l2_config(root_pre: dict[str, Any] | None, ops: tuple[str, ...]) -> bool:
    """Detect L2 membership in one side of the interface's precomputed diff."""
    for content in (root_pre or {}).values():
        for item_diff in content.get("items", {}).values():
            for op in ops:
                for action in item_diff.get(op) or []:
                    if _is_l2_row(action["row"]):
                        return True
    return False


def _l2_teardown_elsewhere(root_pre: dict[str, Any] | None) -> bool:
    """True if access_vlan/trunk_vlan will emit ``no switchport`` for this port."""
    for content in (root_pre or {}).values():
        for item_diff in content.get("items", {}).values():
            removed = item_diff.get(Op.REMOVED) or []
            added = item_diff.get(Op.ADDED) or []
            if not removed or added:
                continue
            for action in removed:
                row = action["row"]
                if "trunk allowed vlan" in row or row.startswith("switchport access vlan"):
                    return True
    return False


def trunk_vlan(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, hw: HardwareView | None = None, **_: Any
) -> common.LogicResult:
    """Diff trunk allowed vlans into incremental add/remove commands.

    Examples:
        old: switchport trunk allowed vlan add 10,20,55
        new: switchport trunk allowed vlan add 10,55,60,70-80

        patch:
            switchport trunk allowed vlan remove 20
            switchport trunk allowed vlan add 60,70-80

    VIDs deleted from ``vlan database`` in the same patch are not removed from
    the trunk — the device drops them from ports when the VLAN itself is deleted.
    """
    pair_as_comma = bool(hw and hw.B4com.CS2148P)

    def _parse_vlans(actions: list[dict[str, Any]]) -> set[int]:
        row = actions[0]["row"]
        # switchport trunk allowed vlan add|remove 10,20,55
        return expand_b4com_vlans(row.split()[-1])

    def _fmt(action: str, vlans: set[int]) -> str:
        return (
            f"switchport trunk allowed vlan {action} "
            f"{','.join(collapse_b4com_vlans(vlans, pair_as_comma=pair_as_comma))}"
        )

    if diff[Op.REMOVED] and not diff[Op.ADDED]:
        # Full trunk teardown — port leaves L2
        yield (False, "no switchport", None)
        return

    if not diff[Op.REMOVED] and diff[Op.ADDED]:
        yield (True, _fmt("add", _parse_vlans(diff[Op.ADDED])), None)
        return

    if diff[Op.REMOVED] and diff[Op.ADDED]:
        removed = _parse_vlans(diff[Op.REMOVED])
        added = _parse_vlans(diff[Op.ADDED])
        # Skip VIDs that vlan database is deleting in this patch.
        to_remove = removed - added - get_deleted_vlans()
        to_add = added - removed
        if to_remove:
            yield (False, _fmt("remove", to_remove), None)
        if to_add:
            yield (True, _fmt("add", to_add), None)
        return

    yield from common.default(rule, key, diff)


def lldp(rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any) -> common.LogicResult:
    """
    Handle the lldp-agent block.
    """
    result = common.default(rule, key, diff, **kwargs)
    for op, cmd, ch in result:
        # Set commands overwrite the previous configuration without an explicit removal.
        if diff[Op.REMOVED] and "set lldp" in cmd:
            pass
        # Remove the trailing select keyword from the undo command.
        elif diff[Op.REMOVED] and cmd.endswith("select"):
            yield (op, " ".join(cmd.split()[:-1]), ch)
        else:
            yield (op, cmd, ch)


def subinterface(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView,
    root_pre: dict[str, Any] | None = None,
    **kwargs: Any,
) -> common.LogicResult:
    """Let VLAN deletion remove its SVI on CS4100/CS6100."""
    if (hw.B4com.CS4100 or hw.B4com.CS6100) and diff[Op.REMOVED] and not diff[Op.ADDED]:
        svi = re.fullmatch(r"vlan1\.(\d+)", key[0])
        # Inspect the full patch: VLAN logic may not have run yet.
        if svi and int(svi.group(1)) in collect_deleted_vlans(root_pre):
            return
    yield from common.default(rule, key, diff, hw=hw, root_pre=root_pre, **kwargs)


def iface(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView | None = None,
    root_pre: dict[str, Any] | None = None,
    **kwargs: Any,
) -> common.LogicResult:
    """Skip interfaces destroyed by breakout and reset per-patch VLAN state."""
    begin_patch(root_pre)
    if interface_removed_by_breakout(key[0], root_pre):
        return
    yield from common.permanent(rule, key, diff, hw=hw, root_pre=root_pre, **kwargs)


def interface_removed_by_breakout(name: str, root_pre: dict[str, Any] | None) -> bool:
    """Match only the port whose breakout changes in this patch."""
    parent = re.fullmatch(r"(?:ce|cd)(\d+)(?:\.\d+)?", name)
    channel = re.fullmatch(r"(?:xe|cd)(\d+)/\d+(?:\.\d+)?", name)
    match = parent or channel
    if match is None:
        return False
    port = match.group(1)
    for content in (root_pre or {}).values():
        for item_diff in content.get("items", {}).values():
            ports = {}
            for op in (Op.ADDED, Op.REMOVED):
                ports[op] = {
                    match.group(1)
                    for action in item_diff.get(op) or []
                    if (match := re.fullmatch(r"port (?:ce|cd)?(\d+) breakout(?: .+)?", action["row"]))
                }
            if parent and port in ports[Op.ADDED] - ports[Op.REMOVED]:
                return True
            if channel and port in ports[Op.REMOVED] - ports[Op.ADDED]:
                return True
    return False


def diff(
    old: OrderedDict[str, Any],
    new: OrderedDict[str, Any],
    diff_pre: OrderedDict[str, Any],
    _pops: tuple[str, ...] = (Op.AFFECTED,),
) -> list[DiffItem]:
    ret = common.default_diff(old, new, diff_pre, _pops)
    vpn_changed = False
    for op, cmd, _, _ in ret:
        if op in {Op.ADDED, Op.REMOVED}:
            vpn_changed |= is_vpn_cmd(cmd)
    if vpn_changed:
        for cmd in list(old.keys()):
            if is_ip_cmd(cmd) and not is_vpn_cmd(cmd):
                del old[cmd]
        ret = common.default_diff(old, new, diff_pre, _pops)
    ret = suppress_ra_l2_transition_diff(ret)
    ret = suppress_no_switchport_removal(ret)
    return ret


def suppress_no_switchport_removal(diff: list[DiffItem]) -> list[DiffItem]:
    """CS2148P: keep ``no switchport`` on ports that stay L3.

    An L3 target may omit an explicit mode, so a target block without
    L2 rows does not mean "enter L2" — the explicit ``no switchport`` marker
    must stay on the device. Only a real transition to L2 (L2 rows appearing
    in the target) may remove it. Blocks left without children are dropped
    entirely.
    """
    result = []
    for item in diff:
        if item.children and any(child.op == Op.REMOVED and child.row == "no switchport" for child in item.children):
            enters_l2 = any(child.op in (Op.ADDED, Op.UNCHANGED) and _is_l2_row(child.row) for child in item.children)
            if not enters_l2:
                children = [
                    child for child in item.children if not (child.op == Op.REMOVED and child.row == "no switchport")
                ]
                if not children:
                    continue
                item = item._replace(children=children)
        result.append(item)
    return result


def suppress_ra_l2_transition_diff(diff: list[DiffItem]) -> list[DiffItem]:
    """Skip suppress-ra removal when the same interface enters L2."""
    result = []
    for item in diff:
        if (
            item.op == Op.AFFECTED
            and item.row.startswith("interface ")
            and any(
                # CS4100: a bare ``switchport`` selects L2 mode.
                (child.op == Op.ADDED and child.row == "switchport")
                # CS2148P: L2 is the device default; entering L2 removes
                # the explicit ``no switchport`` marker.
                or (child.op == Op.REMOVED and child.row == "no switchport")
                for child in item.children
            )
        ):
            # Entering L2 clears suppress-ra automatically on the device.
            item = item._replace(
                children=[
                    child
                    for child in item.children
                    if not (child.op == Op.REMOVED and child.row == "ipv6 nd suppress-ra")
                ]
            )
        result.append(item)
    return result


def is_vpn_cmd(cmd: str) -> bool:
    return cmd.startswith("vrf member")


def is_ip_cmd(cmd: str) -> bool:
    return cmd.startswith(("ip ", "ipv6 "))


def force_commit(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    """
    Handles VRF change logic for b4com devices.

    B4com requires a 'commit' after changing the VRF. The sequence must be:
    1. Remove old VRF -> commit.
    2. Add new VRF -> commit.

    To prevent 'make_patch' from deduplicating adjacent 'commit' commands,
    different direct-flags are used to ensure they are sorted into separate
    positions:
    - Commit after removal (direct=True) is sorted before additions.
    - Commit after addition (direct=False) matches 'commit %order_reverse'
      in .order.

    Additionally, when a VRF is added, all existing IP-related commands
    from the previous configuration must be reapplied as they are wiped
    by the VRF change.
    """
    if diff[Op.REMOVED]:
        row = diff[Op.REMOVED][0]["row"]
        if "ip vrf forwarding" in row:
            yield (False, rule["reverse"].format(*key), None)
            yield (True, "commit", None)

    if diff[Op.ADDED]:
        row = diff[Op.ADDED][0]["row"]
        if "ip vrf forwarding" in row:
            yield from common.default(rule, key, diff, **kwargs)
            yield (False, "commit", None)


def _vrf_changed(root_pre: Any) -> bool:
    """True if a sibling ``ip vrf forwarding`` rule has any ADDED/REMOVED action.

    ``root_pre`` carries the parent block's pre-computed diff (sibling rules of
    the one the logic was called for); we look it over to spot a VRF change on
    the enclosing interface without touching the diff itself.
    """
    for content in (root_pre or {}).values():
        rule_text = content.get("rule", "") if isinstance(content, dict) else ""
        if not isinstance(rule_text, str) or not rule_text.startswith("ip vrf forwarding"):
            continue
        for _key, ops in content.get("items", {}).items():
            if ops.get(Op.ADDED) or ops.get(Op.REMOVED):
                return True
    return False


def vrf_aware_ip(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    root_pre: Any = None,
    hw: Any = None,
    **kwargs: Any,
) -> common.LogicResult:
    """Patch logic for ip/ipv6 address-family rules reacting to a VRF swap.

    A b4com device wipes the addresses hung on an interface when the
    ``ip vrf forwarding`` value is committed (or undone on commit-less models),
    so the patch must re-apply every address that should remain. The diff stays
    original and shows real adds/removes/unchanged IPs — the expansion happens
    only here, at patch time.

    Behaviour matrix (see tests/annet/test_patch/b4com_l3.yaml):
        VRF changed, IPs unchanged     → re-emit every (unchanged) IP
        VRF changed, only removals     → re-emit remaining (unchanged) IPs
        VRF changed, only additions    → emit added + unchanged IPs
        VRF changed, mix add + remove  → emit added + unchanged IPs
        VRF unchanged                  → default behaviour

    REMOVED IPs are deliberately swallowed: the post-VRF-change commit clears
    them on the device, so emitting an explicit ``no ip address …`` would be
    both redundant and (worse) impossible — the address is gone after commit.
    """
    if not _vrf_changed(root_pre):
        if (
            hw is not None
            and (hw.B4com.CS4100 or hw.B4com.CS6100)
            and diff[Op.REMOVED]
            and diff[Op.REMOVED][0]["row"].startswith(("ip address", "ipv6 address"))
        ):
            yield (False, rule["reverse"].format(*key), None)
            yield (True, "commit", None)
            return
        yield from common.default(rule, key, diff, **kwargs)
        return

    if diff.get(Op.ADDED):
        yield (True, diff[Op.ADDED][0]["row"], None)
    elif diff.get(Op.UNCHANGED):
        yield (True, diff[Op.UNCHANGED][0]["row"], None)
    # The VRF change clears removed addresses on the device.
