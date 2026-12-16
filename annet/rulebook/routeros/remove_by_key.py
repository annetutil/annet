from collections.abc import Iterator
from ipaddress import ip_address
from typing import Any

from contextlog import get_logger

from annet.annlib.types import Op
from annet.vendors.library.routeros import (
    RouterOSParseError,
    parse_attrs,
    quote_literal,
    tokenize,
)


def _attrs(row: str) -> dict[str, str]:
    parts = tokenize(row)
    if not parts:
        raise RouterOSParseError(f"Empty RouterOS command: {row!r}")
    start = 1
    if parts[0] == "set" and len(parts) > 1:
        if parts[1] == "[":
            try:
                close = parts.index("]", 2)
            except ValueError as exc:
                raise RouterOSParseError(f"Unclosed selector in RouterOS row: {row!r}") from exc
            # find inside a selector carries identity attributes; read them like shlex did
            start = 2
            parts = parts[:close] + parts[close + 1 :]
        elif "=" not in parts[1]:
            start = 2
    # Keep legacy case-insensitive, last-value-wins extraction and skip non-attribute words.
    attrs = [part for part in parts[start:] if "=" in part]
    return parse_attrs(attrs, row, strict=False, normalize_key=str.lower)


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
            params = _attrs(original_cmd)
        except Exception as e:
            get_logger().error("Command parsing failed: %s", e)
            continue

        # Create remove command using match-case for cleaner logic
        # Selector values are always quoted: find compares value types without
        # conversion, so a bare 192.0.2.1/24 (ip-prefix) or (1+2) (expression)
        # would never match a string property.
        match params:
            case {"name": name}:
                yield True, f"remove name={quote_literal(name)}", None

            case {"peer": peer}:
                if peer.startswith("*"):
                    yield True, "remove about", None
                else:
                    yield True, f"remove peer={quote_literal(peer)}", None

            case {"host": host}:
                yield False, f"remove host={quote_literal(host)}", None

            case {"action": action, "topics": topics}:
                if action.startswith("*"):
                    yield True, "remove invalid", None
                else:
                    yield True, f"remove action={quote_literal(action)} topics={quote_literal(topics)}", None

            case {"address": address, "interface": interface}:
                addr, sep, mask = address.partition("/")
                ip = ip_address(addr)
                if not mask:
                    mask = str(ip.max_prefixlen)
                    address = f"{addr}/{mask}"
                if interface.startswith("*"):
                    yield True, f"remove address={quote_literal(address)}", None
                else:
                    yield True, f"remove address={quote_literal(address)} interface={quote_literal(interface)}", None

            case {"address": address}:
                yield True, f"remove address={quote_literal(address)}", None

            case {"interface": interface, "list": list_name}:
                if interface.startswith("*"):
                    yield True, f"remove list={quote_literal(list_name)}", None
                else:
                    yield (
                        True,
                        f"remove interface={quote_literal(interface)} list={quote_literal(list_name)}",
                        None,
                    )

            case {"comment": comment, "dst-address": dst_address, "gateway": gateway}:
                yield (
                    True,
                    f"remove comment={quote_literal(comment)} dst-address={quote_literal(dst_address)}"
                    f" gateway={quote_literal(gateway)}",
                    None,
                )

            case {"comment": comment, "dst-address": dst_address}:
                yield True, f"remove comment={quote_literal(comment)} dst-address={quote_literal(dst_address)}", None

            case {"disabled": disabled, "topics": topics}:
                # remove all disabled topics
                if disabled == "yes":
                    yield True, f"remove disabled={disabled}", None

            case {"topics": topics}:
                topics = topics.replace(",", ".")
                yield True, f"remove topics~{quote_literal(topics)}", None

            case {"disabled": _}:
                # Always turn off www-ssl
                if "www-ssl" in original_cmd:
                    yield True, "set www-ssl disabled=yes", None
