from __future__ import annotations

from collections import OrderedDict as odict
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from annet.annlib.rbparser import syntax
from annet.rulebook.huawei.misc import parse_version


if TYPE_CHECKING:
    from annet.storage import Device


def config(config_tree: Mapping[str, Any], rules: Mapping[str, Any]) -> odict[str, Any]:
    implicit_config_tree = odict()
    for row, rule in rules.items():
        matched_lines = [line for line in config_tree.keys() if rule["regexp"].match(line)]
        if rule["type"] != "ignore":
            if not any(matched_lines) and row not in config_tree:
                implicit_config_tree[row] = config(odict(), rule["children"])
        for line in matched_lines:
            implicit_config_tree[line] = config(config_tree[line], rule["children"])
    return implicit_config_tree


def compile_rules(device: Device) -> odict[str, Any]:
    return compile_tree(_implicit_tree(device))


def compile_tree(tree: odict[Any, Any]) -> odict[str, Any]:
    rules = odict()
    for _, attrs in tree.items():
        rule = {
            "type": attrs["type"],
            "children": compile_tree(attrs["children"]) if attrs.get("children") else odict(),
            "regexp": attrs["params"]["regexp"] or syntax.compile_row_regexp(attrs["row"]),
        }
        rules[attrs["row"]] = rule
    return rules


def _implicit_tree(device: Device) -> odict[Any, Any]:
    text = ""
    if device.hw.Huawei:
        # Docs on different software versions of "S300, S500, S2700, S5700, and S6700" series:

        # V200R022C00: https://support.huawei.com/enterprise/en/doc/EDOC1100277028/
        # V200R023C00: https://support.huawei.com/enterprise/en/doc/EDOC1100333460/
        # V200R024C00: https://support.huawei.com/enterprise/en/doc/EDOC1100410513/
        # V200R025C00: https://support.huawei.com/enterprise/en/doc/EDOC1100514531/

        # V600R022C00: https://support.huawei.com/enterprise/en/doc/EDOC1100278261/
        # V600R022C10: https://support.huawei.com/enterprise/en/doc/EDOC1100304982/
        # V600R023C00: https://support.huawei.com/enterprise/en/doc/EDOC1100334388/
        # V600R023C10: https://support.huawei.com/enterprise/en/doc/EDOC1100366634/
        # V600R024C00: https://support.huawei.com/enterprise/en/doc/EDOC1100412328/
        # V600R024C10: https://support.huawei.com/enterprise/en/doc/EDOC1100458999/
        # V600R025C00: https://support.huawei.com/enterprise/en/doc/EDOC1100515500/
        # V600R025C10: https://support.huawei.com/enterprise/en/doc/EDOC1100559678/

        is_huawei_yunshan = bool(device.hw.Huawei) and bool(device.hw.soft) and parse_version(device.hw.soft).V == 600

        if device.hw.Huawei.CE:
            text = """
                stp mode mstp
                stp enable
                undo ntp server disable
                undo telnet server disable
                undo dhcp enable
                !user-interface con *
                    user privilege level 3
                !user-interface vty ~
                    protocol inbound all
                netconf
                port link-flap trigger error-down
            """
        elif device.hw.Huawei.NE:
            text = """
                !segment-routing ipv6
                    csid-proportion global-id-block 14 %regexp=csid-proportion global-id-block .*
                !bgp *
                    !ipv4-family unicast
                        undo synchronization
                    !ipv6-family unicast
                        undo synchronization
                !user-interface con *
                    user privilege level 3
                !user-interface vty ~
                    protocol inbound all
                aaa
                    undo user-password complexity-check
                netconf
                """
        elif device.hw.Huawei.Quidway.S5700.S5735I:
            if parse_version(device.hw.soft).R <= 23:
                text = """
                !interface (?!Vlanif|10GE1/0/[56]|Stack-Port).*
                    port link-type access %regexp=port link-type .*
                """

            elif parse_version(device.hw.soft).R >= 24:
                text = """
                !interface (?!Vlanif|10GE1/0/[56]|Stack-Port).*
                    port link-type negotiation-auto %regexp=port link-type .*
                """

            text += """
                interface NULL0
            """

        elif device.hw.Huawei.Quidway.S2x:
            text = """
                !interface (?!Vlanif).*
                    port link-type hybrid %regexp=port link-type .*
                interface NULL0
            """

        else:
            text = """
                stp mode mstp
                !interface X?GigabitEthernet*
                    bpdu enable
                netconf
            """

        if is_huawei_yunshan:
            text += """
                !user-interface vty ~
                    protocol inbound all
            """
    elif device.hw.Arista:
        # This part of configuration will not be visible in configuration
        text = "\n".join(
            (
                "ip load-sharing trident fields ipv6 destination-port source-ip ingress-interface destination-ip "
                "source-port flow-label",
                "ip load-sharing trident fields ip source-ip source-port destination-ip destination-port "
                "ingress-interface",
            )
        )
    elif device.hw.Cisco.Nexus:
        text = r"""
                # This part of configuration will not be visible in configuration if enabled
                snmp-server enable traps link linkDown
                snmp-server enable traps link linkUp
                # The management VRF and its mgmt interface membership always exist
                vrf context management
                interface mgmt0
                    vrf member management
        """
        if (
            device.hw.Cisco.Nexus.N3x.N3432
            # ``tags`` is not declared on the Device protocol (annet/storage.py) but is
            # present on concrete device implementations.
            or (device.hw.Cisco.Nexus.N9x.N9500 and "spine1" in cast(Any, device).tags)
            or device.hw.Cisco.Nexus.N9x.N9316
            or device.hw.Cisco.Nexus.N9x.N9364
        ):
            text += r"""
                # SVI
                !interface Vlan*
                    !shutdown
                !interface mgmt[0-9]*
                    no shutdown
                    mtu 1500
                !interface Ethernet1*
                    no shutdown
                # Loopbacks
                !interface */Loopback[0-9.]+/
                    no shutdown
                # Port-Channels
                !interface */port-channel[0-9.]+/
                    no shutdown
                # BGP
                !router bgp *
                    !neighbor *
                        no shutdown
            """

        elif device.hw.Cisco.Nexus.N3x:
            # Cisco Nexus has some specific related to "shutdown" command
            # Behavior is cheked on Cisco Nexus 3132Q 6.0(2)U6(7)
            text += r"""
                # SVI
                !interface Vlan*
                    !shutdown
                !interface mgmt[0-9]*
                    no shutdown
                # Physical and NOT splitted interfaces and subifs
                !interface */Ethernet1\/[0-9.]*/
                    no shutdown
                # Physical and NOT splitted interfaces and subifs
                !interface */Ethernet1\/[0-9]+\/[0-9.]+/
                    # explicit only
                # Loopbacks
                !interface */Loopback[0-9.]+/
                    no shutdown
                # Port-Channels
                !interface */port-channel[0-9.]+/
                    no shutdown
                # BGP
                !router bgp *
                    !neighbor *
                        no shutdown
            """
    elif device.hw.Cisco:
        # C2900/C3500/C3600/AIR does not support the MTU on a per-interface basis
        if (
            device.hw.Cisco.Catalyst.C2900
            or device.hw.Cisco.Catalyst.C3500
            or device.hw.Cisco.Catalyst.C3600
            or device.hw.Cisco.AIR
        ):
            text += r"""
                !interface */\S*Ethernet\S+/
                    no shutdown
                !interface */Loopback[0-9.]+/
                    no shutdown
                !interface */port-channel[0-9.]+/
                    no shutdown
            """
        elif device.hw.Cisco.XR:
            text += r"""
                !interface */\S*Ethernet\S+/
                    mtu 1500
                    no shutdown
                !interface */Loopback[0-9.]+/
                    no shutdown
                !interface */port-channel[0-9.]+/
                    mtu 1500
                    no shutdown
            """
        else:
            text += r"""
                !interface */\S*Ethernet\S+/
                    mtu 1500
                    no shutdown
                !interface */Loopback[0-9.]+/
                    mtu 1500
                    no shutdown
                !interface */port-channel[0-9.]+/
                    mtu 1500
                    no shutdown
            """
        if device.hw.Cisco.Catalyst:
            # this configuration is not visible in running-config when enabled
            # no vstack and system mtu are default values
            text += r"""
                # line console aaa config
                !line con 0
                    authorization exec default
                no vstack
                system mtu routing 1500
                system mtu jumbo 9000
            """
    elif device.hw.RouterOS:
        text = """
            tool
                mac-server
                    ping
                        set enabled=yes %regexp=set enabled=.*
        """
    elif device.hw.Aruba:
        text = """
            !arm
                no 80mhz-support
                no 160mhz-support
            !rf dot11-6ghz-radio-profile
                disable-arm-wids-functions off %regexp=disable-arm-wids-functions .*
                min-tx-power 12 %regexp=min-tx-power .*
                max-tx-power 18 %regexp=max-tx-power .*
        """

    return parse_text(text)


def parse_text(text: str) -> odict[Any, Any]:
    return syntax.parse_text(
        text,
        {
            "regexp": {
                "default": None,
                "validator": lambda x: syntax.compile_row_regexp(x),
            },
        },
    )
