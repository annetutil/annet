from copy import deepcopy
from ipaddress import ip_address
from typing import Any

from annet.annlib.netdev.views.hardware import HardwareView
from annet.annlib.types import Op
from annet.rulebook import common


def is_ipaddress(address: str) -> bool:
    try:
        ip_address(address)
        return True
    except ValueError:
        return False


def _peer_name(row: str) -> str:
    return row.split()[1]


def _is_remote_as_row(row: str) -> bool:
    parts = row.split()
    return len(parts) >= 4 and parts[2] == "remote-as"


def _is_peer_group_row(row: str) -> bool:
    parts = row.split()
    return len(parts) >= 4 and parts[2] == "peer-group"


def _option_prefix(row: str) -> tuple[str, ...]:
    parts = row.split()
    prefix: tuple[str, ...] = (parts[1], parts[2])
    if parts[2] == "route-map" and parts[-1] in ("in", "out"):
        prefix = (parts[1], parts[2], parts[-1])
    return prefix


def _option_added(rule_pre: dict[str, Any], row: str) -> bool:
    """True when an added row carries the same neighbor option (a change, not a delete)."""
    prefix = _option_prefix(row)
    for item in rule_pre["items"].values():
        for added in item[Op.ADDED]:
            if _option_prefix(added["row"]) == prefix:
                return True
    return False


def _no_row(row: str) -> str:
    """Undo form of a neighbor option row."""
    parts = row.split()
    name, option, values = parts[1], parts[2], parts[3:]
    if option in ("update-source", "advertisement-interval"):
        return f"no neighbor {name} {option}"
    if option == "local-as" and values:
        return f"no neighbor {name} local-as {values[0]}"
    if option == "maximum-prefix" and values:
        return f"no neighbor {name} maximum-prefix {values[0]}"
    return f"no {row}"


def _is_replace_as_removed(rule_pre: dict[str, Any], row: str) -> bool:
    """Whether a removed replace-as row is downgraded to local-as only."""
    parts = row.split()
    if len(parts) < 5 or parts[2] != "local-as" or parts[-1] != "replace-as":
        return False
    base = parts[:-1]
    return any(added["row"].split() == base for item in rule_pre["items"].values() for added in item[Op.ADDED])


def _is_replace_as_added(rule_pre: dict[str, Any], row: str) -> bool:
    """Whether a local-as-only row replaces the same replace-as setting."""
    parts = row.split()
    if len(parts) < 4 or parts[2] != "local-as" or parts[-1] == "replace-as":
        return False
    replaced = parts + ["replace-as"]
    return any(
        removed["row"].split() == replaced for item in rule_pre["items"].values() for removed in item[Op.REMOVED]
    )


class _PeerAnalysis:
    """Peer/group lifecycle facts computed from a ``neighbor ~`` rule_pre."""

    __slots__ = (
        "deleted_groups",
        "deleted_ips",
        "recreated",
        "detached",
        "group_by_ip",
        "moving",
        "groups_with_movers",
        "fully_deleted_groups",
        "reemit",
        "suppress",
    )

    def __init__(self, rule_pre: dict[str, Any] | None) -> None:
        items = (rule_pre or {}).get("items", {})
        removed = [r["row"] for item in items.values() for r in item[Op.REMOVED]]
        added = [r["row"] for item in items.values() for r in item[Op.ADDED]]
        unchanged = [r["row"] for item in items.values() for r in item[Op.UNCHANGED]]

        removed_asn = {_peer_name(r) for r in removed if _is_remote_as_row(r)}
        added_asn = {_peer_name(r) for r in added if _is_remote_as_row(r)}
        self.deleted_groups = {n for n in removed_asn if not is_ipaddress(n)}
        self.deleted_ips = {n for n in removed_asn if is_ipaddress(n)}
        self.recreated = removed_asn & added_asn
        unchanged_asn = {_peer_name(r) for r in unchanged if _is_remote_as_row(r)}
        self.detached = {_peer_name(r) for r in removed if _is_peer_group_row(r)} - unchanged_asn

        self.group_by_ip: dict[str, str] = {}
        for row in removed + unchanged:
            if _is_peer_group_row(row):
                name = _peer_name(row)
                if is_ipaddress(name):
                    self.group_by_ip[name] = row.split()[-1]
        new_group_by_ip: dict[str, str] = {}
        for row in added:
            if _is_peer_group_row(row):
                name = _peer_name(row)
                if is_ipaddress(name):
                    new_group_by_ip[name] = row.split()[-1]

        self.moving = {
            ip for ip, group in self.group_by_ip.items() if ip in new_group_by_ip and group != new_group_by_ip[ip]
        }
        self.groups_with_movers = {self.group_by_ip[ip] for ip in self.moving}
        self.fully_deleted_groups = self.deleted_groups - self.recreated - self.groups_with_movers
        # Dropping a per-peer ASN while joining a group does not delete the peer.
        truly_deleted_ips = self.deleted_ips - self.recreated - new_group_by_ip.keys()
        members_of_recreated = {
            ip for ip, group in self.group_by_ip.items() if group in self.recreated and ip not in truly_deleted_ips
        }
        self.reemit = (self.recreated | self.moving | members_of_recreated) - truly_deleted_ips
        # Global group deletion clears its AF options even when members move
        # to another group or the group is recreated in the same patch.
        self.suppress = (
            self.deleted_groups
            | truly_deleted_ips
            | {ip for ip, group in self.group_by_ip.items() if group in self.deleted_groups}
        )


# Router-level peer analysis of the ``router bgp`` block being patched.
# Populated by ``router_bgp`` before the block children are processed;
# read by ``undo_peer_af`` for cross-block decisions.
_STATE: _PeerAnalysis | None = None


def _block_would_emit(pre: dict[str, Any], hw: HardwareView) -> bool:
    """Dry-run the block children logics: would any row be emitted."""
    for content in pre.values():
        rule_pre = content.copy()
        for key, diff in content["items"].items():
            attrs = deepcopy(rule_pre["attrs"])
            results = attrs["logic"](
                rule=attrs,
                key=key,
                diff=diff,
                hw=hw,
                rule_pre=rule_pre,
                root_pre=pre,
            )
            for direct, _row, _sub in results:
                if direct is not None:
                    return True
    return False


def router_bgp(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView,
    **kwargs: Any,
) -> common.LogicResult:
    """Capture router-level peer facts for address-family logics."""
    global _STATE
    _STATE = None
    if diff[Op.AFFECTED]:
        item = diff[Op.AFFECTED][0]
        children = item["children"]
        for raw_rule, content in children.items():
            if raw_rule.split()[:1] == ["neighbor"]:
                _STATE = _PeerAnalysis(content)
                break
        if not _block_would_emit(children, hw):
            return
        yield (True, item["row"], children)
        return
    if diff[Op.REMOVED] and not hw.B4com.CS2148P:
        # a replacement router bgp block cannot be added in the same commit
        for other_key, other in kwargs["rule_pre"]["items"].items():
            if other_key != key and other[Op.ADDED]:
                rule["force_commit"] = True
                break
    yield from common.default(rule, key, diff, **kwargs)


def address_family(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView,
    **kwargs: Any,
) -> common.LogicResult:
    """Emit the address-family block only if any of its rows would be emitted.

    An unchanged block is emitted too when its unchanged rows must be
    re-applied (a peer/group re-creation at the router level).
    """
    if diff[Op.AFFECTED]:
        item = diff[Op.AFFECTED][0]
        if _block_would_emit(item["children"], hw):
            yield (True, item["row"], item["children"])
        return
    if diff[Op.UNCHANGED]:
        item = diff[Op.UNCHANGED][0]
        if _block_would_emit(item["children"], hw):
            yield (True, item["row"], item["children"])
        return
    yield from common.default(rule, key, diff, **kwargs)


def _undo_peer(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView,
    rule_pre: dict[str, Any],
    cross: _PeerAnalysis | None,
) -> common.LogicResult:
    an = _PeerAnalysis(rule_pre)
    reemit = an.reemit if cross is None else an.reemit | cross.reemit
    suppress = set() if cross is None else cross.suppress
    moving = an.moving | (cross.moving if cross is not None else set())

    if diff[Op.REMOVED]:
        row = diff[Op.REMOVED][0]["row"]
        parts = row.split()
        name = parts[1]
        if name in suppress:
            return
        # Removing the group also removes every option of its members,
        # including peers that inherit the ASN and have no remote-as row.
        if an.group_by_ip.get(name) in an.deleted_groups:
            return
        if _is_remote_as_row(row):
            if is_ipaddress(name):
                yield (False, f"no neighbor {name} remote-as {parts[-1]}", None)
                # a re-created peer cannot be re-added in the same commit
                if name in an.recreated and not hw.B4com.CS2148P:
                    yield (True, "commit", None)
            else:
                if hw.B4com.CS2148P and name in an.recreated:
                    # a group ASN change is a plain remote-as overwrite
                    return
                yield (False, f"no neighbor {name} remote-as {parts[-1]}", None)
                yield (False, f"no neighbor {name} peer-group", None)
                # a re-created group or a group left by its last members
                # cannot be re-filled in the same commit
                if (name in an.recreated or name in an.groups_with_movers) and not hw.B4com.CS2148P:
                    yield (True, "commit", None)
        else:
            if name in an.deleted_ips or name in an.deleted_groups:
                return
            if _is_peer_group_row(row):
                old_group = parts[-1]
                # membership in a deleted group is dropped with the group
                if old_group in an.deleted_groups:
                    return
                if hw.B4com.CS2148P:
                    yield (False, f"no neighbor {name} peer-group", None)
                else:
                    yield (False, f"no neighbor {name} peer-group {old_group}", None)
                    # Finish detaching the peer before applying any new settings.
                    yield (True, "commit", None)
            elif _is_replace_as_removed(rule_pre, row):
                # Removing only replace-as needs the old form in the negation.
                yield (False, f"no {row}", None)
            elif _option_added(rule_pre, row):
                # an added row with the same option means a change, not a delete
                return
            else:
                if cross is not None and hw.B4com.CS2148P and parts[2] == "activate" and name in cross.detached:
                    return
                yield (False, _no_row(row), None)
    elif diff[Op.ADDED]:
        if _is_replace_as_added(rule_pre, diff[Op.ADDED][0]["row"]):
            return
        yield from common.default(rule, key, diff)
    elif diff[Op.MOVED]:
        yield from common.default(rule, key, diff)
    elif diff[Op.UNCHANGED]:
        # a re-created peer/group wipes its options, re-apply the kept ones;
        # on CS2148P only a peer moving to another group is re-created bare
        if hw.B4com.CS2148P:
            reemit = moving
        if key[0].split()[0] in reemit:
            yield (True, diff[Op.UNCHANGED][0]["row"], None)


def undo_peer(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView,
    **kwargs: Any,
) -> common.LogicResult:
    """Router-level neighbor rows of a ``router bgp`` block."""
    yield from _undo_peer(rule, key, diff, hw, kwargs["rule_pre"], None)


def undo_peer_af(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView,
    **kwargs: Any,
) -> common.LogicResult:
    """Address-family neighbor rows, aware of router-level peer lifecycle."""
    yield from _undo_peer(rule, key, diff, hw, kwargs["rule_pre"], _STATE)


def undo_description(
    rule: dict[str, Any],
    key: tuple[str, ...],
    diff: common.DiffDict,
    hw: HardwareView,
    **kwargs: Any,
) -> common.LogicResult:
    if diff[Op.REMOVED] and not diff[Op.ADDED]:
        name = diff[Op.REMOVED][0]["row"].split()[1]
        if hw.B4com.CS2148P and _STATE is not None and name in _STATE.detached:
            return
        yield (False, f"no neighbor {name} description", None)
    elif diff[Op.UNCHANGED] and _STATE is not None:
        # a moved peer is re-created bare, re-apply its kept description
        name = diff[Op.UNCHANGED][0]["row"].split()[1]
        if name in _STATE.moving:
            yield (True, diff[Op.UNCHANGED][0]["row"], None)
    else:
        yield from common.default(rule, key, diff, **kwargs)
