import re
import shlex
from collections.abc import Iterator
from ipaddress import ip_address
from typing import Any

from contextlog import get_logger

from annet.annlib.types import Op


_MEMBER_ATTR = re.compile(r'\s+([-\w]+)=("(?:[^"\\$]|\\.)*"|[^"\\\s]*)(?=\s|$)')


def _list_member_selector(row: str) -> str:
    # Copy quoted export values verbatim: shlex loses RouterOS escape information.
    row = row.strip()
    position = len(row.split(maxsplit=1)[0])
    literals = {}
    while position < len(row):
        match = _MEMBER_ATTR.match(row, position)
        if match is None:
            raise ValueError("Invalid RouterOS interface-list member attributes")
        key, value = match.groups()
        if not value.startswith('"'):
            value = '"' + value.replace("$", r"\$") + '"'
        literals[key.lower()] = value
        position = match.end()
    return f"interface={literals['interface']} list={literals['list']}"


def change(
    key: tuple[str, ...], diff: dict[str, list[dict[str, Any]]], **kwargs: Any
) -> Iterator[tuple[bool, str, None]]:
    """
    Handle RouterOS operations.

    For Op.ADDED: Use the original command
    For Op.REMOVED: Transform 'add ... name=X ...' to 'remove name="X"'
    Then in tabparser.py will transform to 'remove [ find + cmd + ]'
    """
    for added_cmd in diff[Op.ADDED]:
        original_cmd = added_cmd["row"]
        if "note=" in original_cmd:
            original_cmd += " show-at-cli-login=no"
        yield True, original_cmd, None

    for removed_cmd in diff[Op.REMOVED]:
        original_cmd = removed_cmd["row"]

        try:
            parts = shlex.split(original_cmd)
        except Exception as e:
            get_logger().error("Command parsing failed: %s", e)
            continue

        # Parse parameters into dictionary
        params = {}
        for part in parts[1:]:  # Skip the 'add' part
            if "=" in part:
                key_part, value = part.split("=", 1)
                params[key_part.lower()] = value

        # Create remove command using match-case for cleaner logic
        match params:
            case {"name": name}:
                yield True, f'remove name="{name}"', None

            case {"peer": peer}:
                if peer.startswith("*"):
                    yield True, "remove about", None
                else:
                    yield True, f'remove peer="{peer}"', None

            case {"host": host}:
                yield False, f'remove host="{host}"', None

            case {"action": action, "topics": topics}:
                if action.startswith("*"):
                    yield True, "remove invalid", None
                else:
                    yield True, f'remove action="{action}" topics="{topics}"', None

            case {"address": address, "interface": interface}:
                addr, sep, mask = address.partition("/")
                ip = ip_address(addr)
                if not mask:
                    mask = str(ip.max_prefixlen)
                    address = f"{addr}/{mask}"
                if interface.startswith("*"):
                    yield True, f'remove address="{address}"', None
                else:
                    yield True, f'remove address="{address}" interface="{interface}"', None

            case {"address": address}:
                yield True, f'remove address="{address}"', None

            case {"interface": interface, "list": list_name}:
                if interface.startswith("*"):
                    yield True, f'remove list="{list_name}"', None
                else:
                    yield True, f"remove {_list_member_selector(original_cmd)}", None

            case {"comment": comment, "dst-address": dst_address, "gateway": gateway}:
                yield True, f'remove comment="{comment}" dst-address="{dst_address}" gateway="{gateway}"', None

            case {"comment": comment, "dst-address": dst_address}:
                yield True, f'remove comment="{comment}" dst-address="{dst_address}"', None

            case {"disabled": disabled, "topics": topics}:
                # remove all disabled topics
                if disabled == "yes":
                    yield True, f"remove disabled={disabled}", None

            case {"topics": topics}:
                topics = topics.replace(",", ".")
                yield True, f'remove topics~"{topics}"', None

            case {"disabled": _}:
                # Always turn off www-ssl
                if "www-ssl" in original_cmd:
                    yield True, "set www-ssl disabled=yes", None
