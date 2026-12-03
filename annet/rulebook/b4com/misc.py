from typing import Any

from annet.annlib.types import Op
from annet.rulebook import common


def undo_username(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    if diff[Op.REMOVED]:
        unchanged = kwargs["rule_pre"]["items"][key]["unchanged"]
        added = kwargs["rule_pre"]["items"][key]["added"]
        if not unchanged and not added:
            yield (False, f"no username {key[0]}", None)
        else:
            removed_diff = diff[Op.REMOVED][0]["row"]
            if "sshkey" in removed_diff:
                yield (
                    False,
                    f"no username {key[0]} sshkey ssh-rsa{removed_diff.split('ssh-rsa')[-1]}",
                    None,
                )
                return
            yield from common.default(rule, key, diff)
    else:
        yield from common.default(rule, key, diff)


def undo_snmp_view(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    if diff[Op.REMOVED]:
        parts = key[0].split()
        view = parts[0]
        vrf = parts[-1]
        if "vrf" in key[0]:
            yield (False, f"no snmp-server view {view} vrf {vrf}", None)
        else:
            yield (False, f"no snmp-server view {view}", None)
    else:
        yield from common.default(rule, key, diff, **kwargs)


def undo_static_description(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    if diff[Op.REMOVED] and not diff[Op.ADDED]:
        parts = diff[Op.REMOVED][0]["row"].split()
        af = parts[0]
        net = parts[2]
        nh = parts[3]
        if "vrf" in key[0]:
            yield from common.default(rule, key, diff, **kwargs)
        else:
            yield (False, f"no {af} route {net} {nh}", None)
    else:
        yield from common.default(rule, key, diff, **kwargs)


def undo_syslog(rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any) -> common.LogicResult:
    if diff[Op.REMOVED]:
        parts = key[1].split()
        ip = parts[0]
        vrf = parts[-1]
        if "vrf" in key[1]:
            yield (False, f"no logging remote server {ip} vrf {vrf}", None)
        else:
            yield (False, f"no logging remote server {ip}", None)
    else:
        yield from common.default(rule, key, diff, **kwargs)


def undo_snmp_cmnt(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any
) -> common.LogicResult:
    if diff[Op.REMOVED]:
        parts = key[0].split()
        community = parts[0]
        vrf = parts[-1]
        if "vrf" in key[0]:
            yield (False, f"no snmp-server community {community} vrf {vrf}", None)
        else:
            yield (False, f"no snmp-server community {community}", None)
    else:
        yield from common.default(rule, key, diff, **kwargs)


def service(rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, **kwargs: Any) -> common.LogicResult:
    if diff[Op.ADDED]:
        yield (False, diff[Op.ADDED][0]["row"], None)
    elif diff[Op.REMOVED]:
        yield (False, f"service {key[0]} disable", None)
    else:
        yield from common.default(rule, key, diff, **kwargs)
