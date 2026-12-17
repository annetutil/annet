from typing import Any

from annet.annlib.netdev.views.hardware import HardwareView
from annet.annlib.types import Op
from annet.rulebook import common


# VIDs removed from ``vlan database`` in the current patch.
# Set from ``vlan_database`` (global root_pre); read by access/trunk logics.
_deleted_vlans: set[int] = set()
_vlan_db_ran: bool = False
_patch_pre_id: int | None = None


def begin_patch(root_pre: dict[str, Any] | None) -> None:
    """Reset deleted-VID state when a new make_patch root_pre appears."""
    global _deleted_vlans, _vlan_db_ran, _patch_pre_id
    pre_id = id(root_pre) if root_pre is not None else None
    if pre_id != _patch_pre_id:
        _patch_pre_id = pre_id
        _deleted_vlans = set()
        _vlan_db_ran = False


def get_deleted_vlans() -> set[int]:
    return set(_deleted_vlans) if _vlan_db_ran else set()


def collect_deleted_vlans(root_pre: dict[str, Any] | None) -> set[int]:
    """VIDs removed from ``vlan database`` membership lines in this patch."""
    if not root_pre:
        return set()
    content = None
    for rule_name, rule_content in root_pre.items():
        # Key may be raw ``vlan database`` or with ``%logic=...`` suffix.
        if str(rule_name).split("%", 1)[0].strip() == "vlan database":
            content = rule_content
            break
    if not content:
        return set()

    old: set[int] = set()
    new: set[int] = set()
    for item_diff in content.get("items", {}).values():
        for action in item_diff.get(Op.AFFECTED) or []:
            for child in (action.get("children") or {}).values():
                for child_diff in child.get("items", {}).values():
                    for removed in child_diff.get(Op.REMOVED) or []:
                        row = removed["row"]
                        if _is_membership_row(row):
                            old |= _vlans_from_row(row)
                    for added in child_diff.get(Op.ADDED) or []:
                        row = added["row"]
                        if _is_membership_row(row):
                            new |= _vlans_from_row(row)
    return old - new


def vlan_database(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    root_pre: dict[str, Any] | None = None,
    **kwargs: Any,
) -> common.LogicResult:
    """Capture vlan-db deletions from global root_pre for iface logics."""
    global _deleted_vlans, _vlan_db_ran
    begin_patch(root_pre)
    _vlan_db_ran = True
    _deleted_vlans = collect_deleted_vlans(root_pre)
    yield from common.default(rule, key, diff, root_pre=root_pre, **kwargs)


def vlans(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, hw: HardwareView, **kwargs: Any
) -> common.LogicResult:
    if hw.B4com.CS4100 or hw.B4com.CS6100:
        yield from _vlans_cs4100(rule, key, diff, **kwargs)
    elif hw.B4com.CS2148P:
        yield from _vlans_cs2148(rule, key, diff, **kwargs)
    else:
        yield from common.default(rule, key, diff, **kwargs)


def _vlans_cs4100(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    """CS4100: vlan id and name live on one line (``vlan N bridge 1 [name X]``).

    - Name (or other attrs) change for the same VID: apply the new line over the old,
      do not emit ``no vlan ...``.
    - Full VLAN removal: ``no vlan {vid} bridge 1``.
    """
    if diff[Op.ADDED] and diff[Op.REMOVED]:
        yield (True, diff[Op.ADDED][0]["row"], diff[Op.ADDED][0]["children"])
        return

    if diff[Op.REMOVED]:
        yield (False, f"no vlan {key[0]} bridge 1", None)
        return

    yield from common.default(rule, key, diff, **kwargs)


def _is_name_row(row: str) -> bool:
    """CS2100 name line: ``vlan N name FOO`` (membership is ``vlan N`` / ``vlan N-M,...``)."""
    parts = row.split()
    return len(parts) >= 3 and parts[0] == "vlan" and parts[2] == "name"


def _is_membership_row(row: str) -> bool:
    return row.startswith("vlan ") and not _is_name_row(row)


def _vlans_from_row(row: str) -> set[int]:
    return expand_b4com_vlans(row.split()[1])


def _fmt_vlan_list(vlans: set[int]) -> str:
    # CS2100: exactly two consecutive VIDs are comma-separated, not dashed.
    return ",".join(collapse_b4com_vlans(vlans, pair_as_comma=True))


def _vlans_cs2148(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    """CS2100 (CS2148P): membership and name are separate lines.

    Example device config::

        vlan 2-5,999
        vlan 999 name Temp

    - Membership changes are applied as a VID set delta (``no vlan 999``, not
      ``no vlan 2-5,999`` + ``vlan 2-5``).
    - Removing a name line must not emit another ``no vlan N`` — the VLAN itself
      is removed via the membership delta.
    - Name rename / add: just apply the new ``vlan N name ...`` line.
    """
    added = list(diff[Op.ADDED] or [])
    removed = list(diff[Op.REMOVED] or [])

    if added and removed:
        # Same key attr change (typically name rename).
        for action in added:
            yield (True, action["row"], action.get("children"))
        return

    removed_membership = [a for a in removed if _is_membership_row(a["row"])]
    removed_name = [a for a in removed if _is_name_row(a["row"])]
    added_name = [a for a in added if _is_name_row(a["row"])]

    # Name-only removal: membership line owns ``no vlan``.
    if removed_name and not removed_membership and not added:
        return

    items = (kwargs.get("rule_pre") or {}).get("items") or {}
    old_vlans: set[int] = set()
    new_vlans: set[int] = set()
    membership_keys: list[tuple[str, ...]] = []
    for item_key, item_diff in items.items():
        for action in item_diff.get(Op.REMOVED) or []:
            if _is_membership_row(action["row"]):
                membership_keys.append(item_key)
                old_vlans |= _vlans_from_row(action["row"])
        for action in item_diff.get(Op.ADDED) or []:
            if _is_membership_row(action["row"]):
                membership_keys.append(item_key)
                new_vlans |= _vlans_from_row(action["row"])
    membership_keys = sorted(set(membership_keys))

    if membership_keys:
        # One leader emits the full membership delta; followers stay quiet.
        if key == membership_keys[0]:
            to_remove = old_vlans - new_vlans
            to_add = new_vlans - old_vlans
            if to_remove:
                yield (False, f"no vlan {_fmt_vlan_list(to_remove)}", None)
            if to_add:
                yield (True, f"vlan {_fmt_vlan_list(to_add)}", None)
        for action in added_name:
            yield (True, action["row"], action.get("children"))
        return

    yield from common.default(rule, key, diff, **kwargs)


def collapse_b4com_vlans(vlans: set[int], *, pair_as_comma: bool = False) -> list[str]:
    """Collapse VLAN ids into B4Com list tokens.

    CS4100 (default)::

        {3, 5, 10, 11, 12} -> ["3", "5", "10-12"]
        {100, 101}         -> ["100-101"]

    CS2100 (``pair_as_comma=True``): a run of exactly two consecutive VIDs
    is written as two comma-separated ids, not a dash range (device quirk)::

        {3, 5, 10, 11, 12} -> ["3", "5", "10-12"]
        {100, 101}         -> ["100", "101"]
        {2, 3, 4, 5}       -> ["2-5"]
    """
    if not vlans:
        return []
    sorted_vlans = sorted(set(vlans))
    ranges: list[list[int]] = []
    row = [sorted_vlans[0], sorted_vlans[0]]
    for vlan in sorted_vlans[1:]:
        if row[1] == vlan - 1:
            row[1] = vlan
        else:
            ranges.append(row)
            row = [vlan, vlan]
    ranges.append(row)

    tokens: list[str] = []
    for start, end in ranges:
        if start == end:
            tokens.append(str(start))
        elif pair_as_comma and end == start + 1:
            tokens.append(str(start))
            tokens.append(str(end))
        else:
            tokens.append(f"{start}-{end}")
    return tokens


def expand_b4com_vlans(row: str) -> set[int]:
    """Inverse of collapse_b4com_vlans.
    "3,5,10-12" / "2-5,100,101" -> {3, 5, 10, 11, 12} / {2, 3, 4, 5, 100, 101}
    """
    expanded: set[int] = set()
    if not row.strip():
        return expanded
    for part in row.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            left, right = part.split("-", 1)
            expanded.update(range(int(left), int(right) + 1))
        else:
            expanded.add(int(part))
    return expanded
