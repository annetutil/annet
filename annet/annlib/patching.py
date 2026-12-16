from __future__ import annotations

import copy
import operator
import re
import sys
import textwrap
from collections import OrderedDict as odict
from collections import defaultdict
from collections.abc import Iterable, Mapping, MutableMapping, Sequence
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Iterator,
    TypeAlias,
    TypedDict,
    TypeVar,
    cast,
)


if sys.version_info >= (3, 11):
    from typing import NotRequired as NotRequired
else:
    from typing import Union as NotRequired

from annet.rulebook.types import OrderRulebook
from annet.vendors.tabparser import CommonFormatter

from ..types import Diff, Op, OpType
from ..vendors import registry_connector
from .lib import jun_activate, merge_dicts, strip_annotation, uniq
from .rbparser.ordering import compile_ordering_text
from .rulebook.common import call_diff_logic, default_diff, rewrite, rewrite_diff
from .rulebook.common import default as common_default


if TYPE_CHECKING:
    from annet.annlib.netdev.views.hardware import HardwareView
    from annet.reference import RefTracker


# Nested config: mapping of a config row to its children (same shape, recursively).
Config: TypeAlias = dict[str, Any]
# Compiled ACL / patching rulebook: {"local": ..., "global": ...}.
Rules: TypeAlias = dict[str, Any]
# A single ACL rule with its attrs/children.
_AclRule: TypeAlias = dict[str, Any]
# Metadata attached to a match (is_reverse / raw_rule / rule / key ...).
_AclMatch: TypeAlias = dict[str, Any]
# One match: ((rule, is_cr_allowed), match-metadata).
_AclMatchItem: TypeAlias = tuple[tuple[_AclRule, bool], _AclMatch]
# Match metric used to rank matches: (prio, string_similarity).
_AclMetric: TypeAlias = tuple[int, float]


# =====
class AclError(Exception):
    pass


class AclNotExclusiveError(AclError):
    pass


class AclExcludesOrderedError(AclError):
    pass


class PatchRow:
    row: str

    def __init__(self, row: str) -> None:
        self.row = row

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.row == other
        if not isinstance(other, PatchRow):
            return NotImplemented
        return self.row == other.row

    def __hash__(self) -> int:
        return hash(self.row)

    def __str__(self) -> str:
        return self.row


class PatchItem:
    row: str
    child: PatchTree | None
    context: dict[str, str]
    sort_key: tuple[Any, ...]

    def __init__(self, row: str, child: PatchTree | None, context: dict[str, str], sort_key: tuple[Any, ...]) -> None:
        self.row = row
        self.child = child
        self.context = context
        self.sort_key = sort_key

    def to_json(self) -> dict[str, Any]:
        return {
            "row": self.row,
            "child": self.child.to_json() if self.child is not None else None,
            "context": self.context,
            "sort_key": self.sort_key,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> PatchItem:
        return cls(
            row=data["row"],
            child=PatchTree.from_json(data["child"]) if data["child"] is not None else None,
            context=data["context"],
            sort_key=data["sort_key"],
        )

    def __str__(self) -> str:
        return (
            f"PatchItem(\n"
            f"    row={self.row!r},\n"
            f"    child={textwrap.indent(str(self.child), '    ').strip()},\n"
            f"    context={self.context}\n"
            f"    sort_key={self.sort_key}\n"
            f")"
        )


class PatchTree:
    itms: list[PatchItem]

    def __init__(self, row: str | None = None) -> None:
        self.itms = []
        if row:
            self.add(row, {})

    def add(self, row: str, context: dict[str, str], sort_key: tuple[Any, ...] = ()) -> None:
        self.itms.append(PatchItem(row, None, context, sort_key))

    def add_block(
        self,
        row: str,
        subtree: PatchTree | None = None,
        context: dict[str, str] | None = None,
        sort_key: tuple[Any, ...] = (),
    ) -> PatchTree:
        if subtree is None:
            subtree = PatchTree()
        if context is None:
            context = {}
        self.itms.append(PatchItem(row, subtree, context, sort_key))
        return subtree

    def items(self) -> Iterator[tuple[str, PatchTree | None]]:
        for item in self.itms:
            yield str(item.row), item.child

    def asdict(self) -> odict[str, Any]:
        ret: odict[str, Any] = odict()
        for row in uniq(i.row for i in self.itms):
            subtrees = []
            for i in self.itms:
                if i.row == row and i.child is not None:
                    subtrees.append(i.child.asdict())
            if subtrees:
                ret[str(row)] = merge_dicts(*subtrees)
            else:
                ret[str(row)] = None
        return ret

    def to_json(self) -> list[dict[str, Any]]:
        return [i.to_json() for i in self.itms]

    @classmethod
    def from_json(cls, data: list[dict[str, Any]]) -> PatchTree:
        ret = cls()
        ret.itms = [PatchItem.from_json(i) for i in data]
        return ret

    def sort(self) -> None:
        self.itms.sort(key=operator.attrgetter("sort_key"))
        for item in self.itms:
            if item.child is not None:
                item.child.sort()

    def __bool__(self) -> bool:
        return bool(self.itms)

    def __str__(self) -> str:
        n = ",\n"
        itms = map(lambda x: textwrap.indent(str(x), "    "), self.itms)
        return f"PatchTree(\n    itms=[\n{textwrap.indent(n.join(itms), '    ')}\n    ]\n)"


def string_similarity(s: str, pattern: str) -> float:
    """
    >>> string_similarity("abc", "ab")
    0.6666666666666666
    >>> string_similarity("aabb", "ab")
    0.5
    >>> string_similarity("aabb", "x")
    0.0
    >>> string_similarity("a", "ab")
    1.0
    """
    return len(set(s) & set(pattern)) / len(s)


class _ReversedSortWrapper:
    def __init__(self, obj: Any) -> None:
        self.obj = obj

    def __lt__(self, other: _ReversedSortWrapper) -> bool:
        return not (self.obj < other.obj)


def reversed_sort_by(obj: Any) -> _ReversedSortWrapper:
    return _ReversedSortWrapper(obj)


_PatchRowSortItem: TypeAlias = tuple[
    float,
    # position of a row inside current block, might be negative for reverse commands
    tuple[str, ...],
    # "key" of a row: a tuple of regex groups that this row matched
    # note: position will be used for sorting, but keys are used only for grouping
]
PatchRowSortKey: TypeAlias = tuple[
    tuple[_PatchRowSortItem, ...],  # path from rulebook root to the deepest match
    bool,  # is direct command?
]


class Orderer:
    def __init__(self, rb: OrderRulebook, vendor: str) -> None:
        self.rb = rb
        self.vendor = vendor

    def ref_insert(self, ref_tracker: RefTracker) -> None:
        for ref, _ in reversed(ref_tracker.configs()):
            self.insert(ref)
        for _, defs in reversed(ref_tracker.configs()):
            self.insert(defs)

    def insert(self, rules: str | dict[str, Any]) -> None:
        if isinstance(rules, dict):
            fmtr = CommonFormatter()
            rules = fmtr.join(rules)
        rb = compile_ordering_text(rules, self.vendor)
        self.rb = rb + self.rb

    def get_order(
        self,
        row: tuple[str, ...],
        cmd_direct: bool,
        keys: tuple[tuple[str, ...], ...] = (),  # keys are not present when ordering config
        scope: str | None = None,
    ) -> PatchRowSortKey:
        block_exit = registry_connector.get()[self.vendor].exit

        vectors: list[
            tuple[
                tuple[
                    float, ...
                ],  # weight(=priority) of a vector, shows how well the vector matches the row, best one wins
                PatchRowSortKey,  # key that will be used to order patch rows
            ]
        ] = []

        # we might have to consider several paths through the rulebook,
        # so we do it in BFS-style: start from the root and go deeper where possible
        queue: list[
            tuple[
                # prefixes: gradually constructed from scratch
                tuple[float, ...],  # weights prefix
                tuple[_PatchRowSortItem, ...],  # vector prefix
                # suffixes: gradually deconstructed until exhausted
                tuple[str, ...],  # row suffix
                tuple[tuple[str, ...], ...],  # keys suffix
                #
                OrderRulebook,  # children
            ]
        ] = [
            (
                (),
                (),
                row,
                keys,
                self.rb,
            )
        ]

        while queue:
            weights_prefix, vector_prefix, row_suffix, keys_suffix, children = queue.pop()

            # Every child would yield the same sort key for a complete command.
            if not row_suffix:
                vectors.append((weights_prefix, (vector_prefix, cmd_direct)))
                continue

            # shared instance that will be stored in the queue several times and mutated simultaneously,
            # this is done this way to avoid walking over children twice: we do only one pass both collecting children
            # and filling the queue
            sub_children: OrderRulebook = []

            for rb_idx, (raw_rule, rule) in enumerate(children, start=0):
                rb_attrs = rule["attrs"]

                key: tuple[str, ...]
                if not keys_suffix:  # we are either ordering a config or keys are somehow exhausted - not a problem
                    key = ()
                else:
                    key = keys_suffix[0]

                if (rule_scope := rb_attrs["scope"]) is not None and scope not in rule_scope:
                    continue

                row_item = row_suffix[0]
                direct_matched = bool(rb_attrs["direct_regexp"].match(row_item))
                order_reverse = rb_attrs["order_reverse"]

                # global rules
                if rule["attrs"]["global"]:
                    sub_children.append((raw_rule, rule))

                if not order_reverse and (direct_matched or rb_attrs["reverse_regexp"].match(row_item)):
                    if direct_matched:
                        weight = string_similarity(row_item, rb_attrs["direct_regexp"].pattern)
                    else:
                        # sometimes the same command matched one rule in "direct" direction,
                        # and the other rule in "reverse" direction; for example 'remove add' on Routeros is both
                        # a direct command for 'remove' and a reverse command for 'add'; in such case the "direct"
                        # option should be choosed, so we deprioritize reverse matches by reducing their weight:
                        weight = string_similarity(row_item, rb_attrs["reverse_regexp"].pattern) * 0.5

                    if rule["attrs"]["split"]:
                        # note: create new list so that later we do not mutate previous instances
                        sub_children = rule["children"].copy()
                    else:
                        sub_children.extend(rule["children"])

                    is_final_cmd_item = len(row_suffix) == 1
                    queue.append(
                        (
                            weights_prefix + (weight,),
                            vector_prefix + ((rb_idx * (-1 if is_final_cmd_item and not cmd_direct else +1), key),),
                            row_suffix[1:],
                            keys_suffix[1:],
                            sub_children,  # note: mutable copy
                        )
                    )

                elif order_reverse and not cmd_direct and direct_matched:
                    weight = string_similarity(row_item, rb_attrs["direct_regexp"].pattern)
                    sub_children[:] = []
                    queue.append(
                        (
                            weights_prefix + (weight,),
                            vector_prefix + ((+rb_idx, key),),
                            row_suffix[1:],
                            keys_suffix[1:],
                            sub_children,  # note: mutable copy
                        )
                    )

                elif block_exit and block_exit == row_item:
                    sub_children[:] = []
                    vectors.append(
                        (
                            weights_prefix + (float("inf"),),
                            (vector_prefix + ((float("inf"), ()),), cmd_direct),
                        )
                    )

                else:
                    pass

            # we reached a leaf - submit results
            if not sub_children:
                vectors.append(
                    (
                        weights_prefix,
                        (vector_prefix, cmd_direct),
                    )
                )

        if not vectors:
            # no match -> zero index
            return (
                (
                    (
                        0,  # position
                        (),  # key
                    ),
                ),
                cmd_direct,
            )

        vectors.sort(
            key=lambda x: (
                -len(x[1][0]),  # pick vectors with most precise position
                reversed_sort_by(x[0]),  # then amongst them ones with the biggest weight
                x[1],  # if there are multiple options - pick the one with smallest index
            )
        )

        return (
            vectors[0][  # the coolest vector - the one we are looking for!
                1
            ]  # pass only sort key, weights are no longer important
        )

    def order_config(self, config: dict[str, Any], _path: tuple[str, ...] = ()) -> dict[str, Any]:
        if self.vendor not in registry_connector.get():
            return config
        if not config:
            return odict()

        ret: dict[str, Any] = {}
        sort_keys: dict[str, PatchRowSortKey] = {}

        reverse_prefix = registry_connector.get()[self.vendor].reverse
        for row, children in config.items():
            cmd_direct = not row.startswith(reverse_prefix)

            sort_key = self.get_order(_path + (row,), cmd_direct=cmd_direct)
            children = self.order_config(children, _path=(*_path, row))
            ret[row] = children
            sort_keys[row] = sort_key

        return odict((row, children) for row, children in sorted(ret.items(), key=lambda kv: sort_keys[kv[0]]))


# =====
def apply_acl(
    config: Config,
    rules: Rules,
    fatal_acl: bool = False,
    exclusive: bool = False,
    with_annotations: bool = False,
    forbid_ordered: bool = False,
    rb: dict[str, Any] | None = None,
    _path: tuple[str, ...] = (),
    _ordered_paths: set[tuple[str, ...]] | None = None,
) -> odict[str, Any]:
    if _ordered_paths is None:
        _ordered_paths = set()
        if forbid_ordered:
            _ordered_paths = filter_rows_by_rulebook_selector(config, rb, "ordered") or set()

    passed: odict[str, Any] = odict()
    for row, children in config.items():
        full_path = _path + (row,)
        if with_annotations:
            # do not pass annotations through ACL
            test_row = strip_annotation(row)
        else:
            test_row = row
        try:
            match, children_rules = match_row_to_acl(test_row, rules, exclusive)
        except AclNotExclusiveError as err:
            raise AclNotExclusiveError("'%s', %s" % ("/ ".join(full_path), err))
        if match:
            assert children_rules is not None
            if not (match["is_reverse"] and all(match["attrs"]["cant_delete"])):
                passed[row] = apply_acl(
                    config=children,
                    rules=children_rules,
                    fatal_acl=fatal_acl,
                    exclusive=exclusive,
                    with_annotations=with_annotations,
                    forbid_ordered=forbid_ordered,
                    rb=rb,
                    _path=full_path,
                    _ordered_paths=_ordered_paths,
                )
        elif fatal_acl:
            raise AclError(" / ".join(full_path))
        elif full_path in _ordered_paths:
            raise AclExcludesOrderedError(f"row is marked %ordered but excluded by filter-acl: {' / '.join(full_path)}")
    return passed


# The 4th tuple element ("match") is opaque to this function — it is only carried
# through untouched — so it is generic; callers use different shapes for it
# (annet.types.Diff uses a dict, annet.annlib.filter_acl uses int | None).
_MatchT = TypeVar("_MatchT")


def apply_acl_diff(
    diff: list[tuple[OpType, str, Any, _MatchT]], rules: Rules
) -> list[tuple[OpType, str, Any, _MatchT]]:
    passed: list[tuple[OpType, str, Any, _MatchT]] = []
    for op, row, children, d_match in diff:
        (match, children_rules) = match_row_to_acl(row, rules)
        if match:
            assert children_rules is not None
            if op == Op.REMOVED and all(match["attrs"]["cant_delete"]):
                op = Op.AFFECTED
            children = apply_acl_diff(children, children_rules)
            passed.append((op, row, children, d_match))
    return passed


def mark_unchanged(diff: Diff) -> Diff:
    passed: Diff = []
    for op, row, children, d_match in diff:
        if op == Op.AFFECTED:
            children = mark_unchanged(children)
            if all(x[0] == Op.UNCHANGED for x in children):
                op = Op.UNCHANGED
        passed.append((op, row, children, d_match))
    return passed


def strip_unchanged(diff: Diff) -> Diff:
    passed: Diff = []
    for op, row, children, d_match in diff:
        if op == Op.UNCHANGED:
            continue
        children = strip_unchanged(children)
        passed.append((op, row, children, d_match))
    return passed


def _can_skip_children(rules: Rules) -> bool:
    # Custom diff handlers run before the parent emits its removal command.
    for (_, rule), _ in _rules_local_global(rules):
        if rule["type"] == "ignore":
            continue
        attrs = rule["attrs"]
        if (attrs["logic"], attrs["diff_logic"]) not in ((common_default, default_diff), (rewrite, rewrite_diff)):
            return False
        if rule["children"] and not _can_skip_children(rule["children"]):
            return False
    return True


def prune_removed_blocks(old: Config, new: Config, rb: Mapping[str, Any]) -> Config:
    """Keep only the header of top-level blocks deleted by the default patch logic."""
    # A case-insensitive match can turn an apparent removal into an update.
    new_rows = {row.lower() for row in new}
    result = old.copy()
    for row, children in old.items():
        if not children or row.lower() in new_rows:
            continue
        match, child_rules = _match_row_to_rules(row, rb["patching"])
        if not match or child_rules is None:
            continue
        attrs = match["attrs"]
        if attrs["logic"] is not common_default or attrs["diff_logic"] is not default_diff or attrs["ignore_case"]:
            continue
        if _can_skip_children(child_rules):
            result[row] = odict()
    return result


def make_diff(
    old: MutableMapping[str, Any],
    new: MutableMapping[str, Any],
    rb: Mapping[str, Any],
    acl_rules_list: list[Rules | None],
) -> Diff:
    # do not let the logic code modify the config
    old = copy.deepcopy(old)
    new = copy.deepcopy(new)
    diff_pre = apply_diff_rb(old, new, rb)
    # old/new/diff_pre are OrderedDicts at runtime; call_diff_logic returns
    # rulebook.common.DiffItem tuples which are structurally the annet.types.Diff shape.
    diff: Diff = cast(
        Diff,
        call_diff_logic(
            cast("odict[Any, Any]", diff_pre),
            cast("odict[Any, Any]", old),
            cast("odict[Any, Any]", new),
        ),
    )
    for acl_rules in acl_rules_list:
        if acl_rules is not None:
            diff = apply_acl_diff(diff, acl_rules)
    diff = mark_unchanged(diff)
    return diff


def apply_diff_rb(
    old: MutableMapping[str, Any], new: MutableMapping[str, Any], rb: Mapping[str, Any]
) -> dict[str, Any]:
    """Diff pre is a odict {(key, diff_logic): {}}"""
    diff_pre: dict[str, Any] = odict()
    for row in list(uniq(old, new)):
        match, children_rules = _match_row_to_rules(row, rb["patching"])
        if match:
            diff_pre[row] = {
                "match": match,
                "subtree": apply_diff_rb(
                    old.get(row, odict()),
                    new.get(row, odict()),
                    rb={"patching": children_rules},  # only the part related to patching rules is needed
                ),
            }
        else:
            old.pop(row, None)
            new.pop(row, None)
    return diff_pre


def filter_rows_by_rulebook_selector(
    config: Config, rb: dict[str, Any] | None, selector: str
) -> set[tuple[str, ...]] | None:
    if not rb:
        return None
    ret: set[tuple[str, ...]] = set()
    _filter_rows_by_rulebook_selector(config, rb, selector, ret)
    return ret


def _filter_rows_by_rulebook_selector(
    config: Config,
    rb: dict[str, Any],
    selector: str,
    ret: set[tuple[str, ...]],
    path: tuple[str, ...] = (),
) -> None:
    for row in config:
        match, children_rules = _match_row_to_rules(row, rb["patching"])
        if match:
            full_path = path + (row,)
            if match["attrs"].get(selector):
                ret.add(full_path)
            _filter_rows_by_rulebook_selector(
                config[row],
                {"patching": children_rules},
                selector,
                ret,
                full_path,
            )


def make_pre(diff: Diff, _parent_match: dict[str, Any] | None = None) -> dict[str, Any]:
    pre: dict[str, Any] = odict()
    reversals: defaultdict[str, set[str]] = defaultdict(set)
    for position, (op, row, children, match) in enumerate(diff):
        if _parent_match and _parent_match["attrs"]["multiline"]:
            # If the parent rule was a multiline, everything inside it becomes its content.
            # This means common.default() and the fake __MULTILINE_BODY__ rule are forcibly
            # applied to it.
            match = {
                "raw_rule": "__MULTILINE_BODY__",
                "rule": "__MULTILINE_BODY__",
                "key": row,
                "attrs": {
                    "comment": [],
                    "logic": common_default,  # works perfectly with multilines and a trimmed rule
                    "multiline": True,
                    "context": _parent_match["attrs"]["context"],
                },
            }
        raw_rule = match["raw_rule"]
        key = match["key"]

        # prevent generation of duplicate command when
        # replacing "do" with "undo" command, or vise versa
        if "reverse" in match["attrs"] and op in (Op.ADDED, Op.REMOVED):
            if row in reversals[{Op.ADDED: Op.REMOVED, Op.REMOVED: Op.ADDED}[op]]:
                continue
            reversals[op].add(match["attrs"]["reverse"].format(*key))

        if raw_rule not in pre:
            pre[raw_rule] = {
                "rule": match["rule"],
                "attrs": match["attrs"],
                "items": odict(),
                "positions": {},
            }
        if key not in pre[raw_rule]["items"]:
            pre[raw_rule]["items"][key] = {
                Op.ADDED: [],
                Op.REMOVED: [],
                Op.MOVED: [],
                Op.AFFECTED: [],
                Op.UNCHANGED: [],
            }
            pre[raw_rule]["positions"][key] = position

        pre[raw_rule]["items"][key][op].append(
            {
                "row": row,
                "children": make_pre(
                    diff=children,
                    _parent_match=match,
                ),
            }
        )
    return pre


_comment_macros = {
    "!!HYES!!": (
        "!!question!![Y/N]!!answer!!Y!! !!question!![y/n]!!answer!!Y!! !!question!![Yes/All/No/Cancel]!!answer!!Y!!"
    )
}


class _PreAttrs(TypedDict):
    logic: Callable[..., Iterable[tuple[bool | None, str, odict[str, _Pre] | None]]]
    diff_logic: Callable[..., Any]
    regexp: re.Pattern[str]
    reverse: str
    comment: list[str]
    multiline: bool
    parent: NotRequired[bool]
    force_commit: bool
    ignore_case: bool
    ordered: bool
    context: Any


class _DiffItem(TypedDict):
    row: str
    children: odict[str, _Pre]


class _Pre(TypedDict):
    rule: str
    attrs: _PreAttrs
    items: odict[tuple[str, ...], dict[OpType, list[_DiffItem]]]
    positions: dict[tuple[str, ...], int]


class _PatchRow(TypedDict):
    row: tuple[str, ...]
    keys: tuple[tuple[str, ...], ...]
    attrs: _PreAttrs
    direct: bool
    rules: tuple[str, ...]
    sort_key: tuple[Any, ...]


def iterate_over_pre(
    pre: Mapping[str, _Pre],
) -> Iterable[tuple[str, _Pre, tuple[str, ...], dict[OpType, list[_DiffItem]]]]:
    """
    Walk a pre in the order the rows had in the config, not in rulebook order.

    A block's rows are bucketed by the rulebook rule that matched them, so walking
    the buckets as they lie would emit all rows of one rule, then all rows of the
    next. Every (rule, key) group remembers where it stood in the block, and the
    positions are unique - they are the index of the row that opened the group.
    """
    groups = [
        (content["positions"][key], raw_rule, content, key, diff)
        for raw_rule, content in pre.items()
        for key, diff in content["items"].items()
    ]
    for _, raw_rule, content, key, diff in sorted(groups, key=operator.itemgetter(0)):
        yield raw_rule, content, key, diff


def _iterate_over_patch(
    pre: odict[str, _Pre],
    hw: HardwareView,
    do_commit: bool,
    add_comments: bool,
) -> Iterable[_PatchRow]:
    for _, content, key, diff in iterate_over_pre(pre):
        rule_pre = content.copy()
        attrs = copy.deepcopy(rule_pre["attrs"])
        iterable = attrs["logic"](
            rule=attrs,
            key=key,
            diff=diff,
            hw=hw,
            rule_pre=rule_pre,
            root_pre=pre,
        )
        for direct, row, sub_pre in iterable:
            if direct is None:
                continue

            if add_comments:
                comments = " ".join(attrs["comment"])
                for macro, m_value in _comment_macros.items():
                    comments = comments.replace(macro, m_value)
                if comments:
                    row = f"{row} {comments}"

            if not do_commit and attrs.get("force_commit", False):
                # if do_commit is false skip patch that couldn't be applied without commit
                continue

            if sub_pre is None:
                # leaf -> emit itself
                yield _PatchRow(
                    row=(row,),
                    keys=(key,),
                    attrs=attrs.copy(),
                    direct=direct,
                    rules=(content["rule"],),
                    sort_key=(),
                )

            else:
                # block
                children = list(
                    _iterate_over_patch(
                        sub_pre,
                        hw=hw,
                        add_comments=add_comments,
                        do_commit=do_commit,
                    )
                )
                if not children:
                    # block, no children -> emit itself
                    yield _PatchRow(
                        row=(row,),
                        keys=(key,),
                        attrs=attrs.copy(),
                        direct=direct,
                        rules=(content["rule"],),
                        sort_key=(),
                    )
                for sub_row in children:
                    # block, has children -> emit only children
                    yield _PatchRow(
                        row=(row, *sub_row["row"]),
                        keys=(key, *sub_row["keys"]),
                        attrs=sub_row["attrs"],
                        direct=sub_row["direct"],
                        rules=(content["rule"], *sub_row["rules"]),
                        sort_key=(),
                    )


def sort_patch_rows(orderer: Orderer, patch_rows: list[_PatchRow]) -> None:
    """
    regular sorting will not work here
    consider this case:
    ```huawei.order
    interface *
        ip address
        ipv6 address
    ```
    ```patch
    interface A
        ip address 123
        ipv6 address AB::CD

    interface B
        ip address 234
        ipv6 address CD::EF
    ```

    If we just take the indices of rulebook entries, then we get this result:
    ```
    interface A ip address 123       -> (0, 0)
    # ^ we took 0-th entry at the root ('interface *' block), and then 0-th entry there ('ip address' line)
    interface A ipv6 address AB::CD  -> (0, 1)
    interface B ip address 234       -> (0, 0)
    interface B ipv6 address CD::EF  -> (0, 1)
    ```
    If we then sort this, we get this:
    ```
    interface A ip address 123       -> (0, 0)
    interface B ip address 234       -> (0, 0)
    interface A ipv6 address AB::CD  -> (0, 1)
    interface B ipv6 address CD::EF  -> (0, 1)
    ```
    which is not good, since commands of the same interface are not interleaved.

    The solution is to not only use indices while sorting, but also consider the keys (see _PatchRowSortItem above):
    ```
    interface A ip address 123       -> ((0, A), (0, ()))
    interface A ipv6 address AB::CD  -> ((0, A), (1, ()))
    interface B ip address 234       -> ((0, B), (0, ()))
    interface B ipv6 address CD::EF  -> ((0, B), (1, ()))
    ```
    We should sort that by indices, while simultaneously group by keys:
      at some particular index the lines must be grouped by key.
    It prevents orderings like this, since at index 0 in the root lines are not grouped by key:
    ```
    interface A ip address 123       -> ((0, A), (0, ()))
    interface B ip address 234       -> ((0, B), (0, ()))
    interface A ipv6 address AB::CD  -> ((0, A), (1, ()))
    interface B ipv6 address CD::EF  -> ((0, B), (1, ()))
    #                                        ^ mess in this column
    ```
    """

    string_idxs: dict[tuple[tuple[str, ...], ...], int] = {}

    for i, row in enumerate(patch_rows):
        orderer_pos, direct = orderer.get_order(
            row=row["row"],
            keys=row["keys"],
            cmd_direct=row["direct"],
            scope="patch",
        )

        # record where each command key first occured - all other occurences will be attempted to be placed nearby
        keys = tuple(key for _, key in orderer_pos)
        for prefix_size in range(len(keys) + 1):
            prefix = keys[:prefix_size]
            if prefix not in string_idxs:
                string_idxs[prefix] = i

        sort_key: list[
            tuple[
                float,  # index
                str,  # raw rule that was matched in vendor.rul
                bool,  # cmd_direct
                int,  # index of the command key, will be used for grouping
            ]
        ] = []
        for j, (idx, _) in enumerate(orderer_pos):
            sort_key.append(
                (
                    idx,
                    row["rules"][j] if j < len(row["rules"]) else "",
                    True if j < len(row["row"]) - 1 else row["direct"],
                    string_idxs[keys[: j + 1]],
                )
            )
        # since we want smallest, and [] < [-1], we need to pad the sorting key with zeros
        # otherwise we will get order [],[-1],[+1] instead of [-1],[],[+1]
        sort_key.append(
            (
                0,
                "",
                False,
                0,
            )
        )

        row["sort_key"] = (sort_key, direct, keys)
    patch_rows.sort(key=operator.itemgetter("sort_key"))


def make_patch(
    pre: odict[str, _Pre],
    rb: dict[str, OrderRulebook],  # not correct, but good enough for now; TODO: make typeddict for this
    hw: HardwareView,
    add_comments: bool,
    orderer: Orderer | None = None,
    do_commit: bool = True,
) -> PatchTree:
    if not orderer:
        orderer = Orderer(rb["ordering"], hw.vendor or "")

    patch_rows = list(
        _iterate_over_patch(
            pre,
            hw,
            add_comments=add_comments,
            do_commit=do_commit,
        )
    )
    sort_patch_rows(orderer, patch_rows)

    tree = PatchTree()
    for patch_row in patch_rows:
        node = tree
        for i, x in enumerate(patch_row["row"]):
            if not node.itms or node.itms[-1].row != x:
                if not patch_row["attrs"].get("parent", False) or not patch_row["direct"]:
                    subtree = None
                else:
                    subtree = PatchTree()
                node.itms.append(PatchItem(x, subtree, patch_row["attrs"]["context"], patch_row["sort_key"]))

                if patch_row["attrs"].get("force_commit", False):
                    node.itms.append(PatchItem("commit", None, patch_row["attrs"]["context"], patch_row["sort_key"]))

            if i != len(patch_row["row"]) - 1:
                if node.itms[-1].child is None:
                    node.itms[-1].child = PatchTree()
                node = node.itms[-1].child

    tree.sort()
    return tree


def _aggregate_cant_delete(matches: list[_AclMatchItem]) -> list[bool] | None:
    """Combine cant_delete across the rules that matched the row, not just the selected one.

    The row is protected (cant_delete=1) only if *every* matching generator
    asked to protect it; if at least one matching generator has no %cant_delete,
    the row stays deletable (cant_delete=0).

    Caller must pass only the best matches (rules that share the top metric),
    otherwise a less specific generic rule like `diffserv domain *` would
    override a specific one like `diffserv domain default %cant_delete`.
    """
    flags = [flag for (rule, _is_cr_allowed), _other in matches for flag in rule["attrs"]["cant_delete"]]
    if not flags:
        return None
    return [all(flags)]


def _best_matches(matches_with_metric: list[tuple[_AclMetric, _AclMatchItem]]) -> list[_AclMatchItem]:
    """Pick the matches that share the top metric (prio, string_similarity).

    `_find_acl_matches` already sorts matches by metric in descending order, so
    the best metric is at the head of the list.
    """
    if not matches_with_metric:
        return []
    top_metric = matches_with_metric[0][0]
    return [item for metric, item in matches_with_metric if metric == top_metric]


def match_row_to_acl(row: str, rules: Rules, exclusive: bool = False) -> tuple[_AclMatch | None, Rules | None]:
    matches_with_metric = _find_acl_matches(row, rules)
    if matches_with_metric:
        matches = [item for _metric, item in matches_with_metric]
        match, children_rules = _select_match(matches, rules)
        # cant_delete and exclusivity must only consider rules that matched the
        # row equally well (same %prio and same string_similarity).  Otherwise
        # a generic catch-all like `diffserv domain *` would drop the
        # `%cant_delete` flag set by a more specific `diffserv domain default
        # %cant_delete` and the row would be wrongly deleted.
        best_matches = _best_matches(matches_with_metric)
        # A row like `undo shutdown` can match both the direct rule `undo
        # shutdown %cant_delete` and the *reverse* form of a sibling rule
        # `shutdown` with the very same metric.  These are different commands,
        # so the reverse match must not dilute the `%cant_delete` set on the
        # selected (direct) rule.  Keep only the best matches that matched in the
        # same direction as the selected match before aggregating.
        if match is not None:
            best_matches = [m for m in best_matches if m[1]["is_reverse"] == match["is_reverse"]]
        if exclusive:
            gen_cant_delete: dict[str, Any] = {}
            for best_match in best_matches:
                names = best_match[0][0]["attrs"]["generator_names"]
                flags = best_match[0][0]["attrs"]["cant_delete"]
                for name, flag in zip(names, flags):
                    if name not in gen_cant_delete:
                        gen_cant_delete[name] = flag
                    else:
                        gen_cant_delete[name] &= flag
            can_delete = {name: flag for name, flag in gen_cant_delete.items() if not flag}
            if len(can_delete) > 1:
                generator_names = ", ".join(can_delete.keys())
                raise AclNotExclusiveError("generators: '%s'" % generator_names)
        if match is not None:
            aggregated = _aggregate_cant_delete(best_matches)
            if aggregated is not None:
                match = match.copy()
                match["attrs"] = match["attrs"].copy()
                match["attrs"]["cant_delete"] = aggregated
        return match, children_rules
    return (None, None)  # (match, children_rules)


def _match_row_to_rules(row: str, rules: Rules) -> tuple[_AclMatch | None, Rules | None]:
    if matches := _find_rules_matches(row, rules):
        return _select_match(matches, rules)
    return None, None


def _find_acl_matches(row: str, rules: Rules) -> list[tuple[_AclMetric, _AclMatchItem]]:
    res: list[tuple[_AclMetric, _AclMatchItem]] = []
    juniper_row = None
    for regexp_key in ["direct_regexp", "reverse_regexp"]:
        for (_, rule), is_global in _rules_local_global(rules):
            row_to_match = row
            if rule["attrs"]["vendor"] == "juniper":
                if juniper_row is None:
                    juniper_row = jun_activate(row)
                row_to_match = juniper_row
            match = rule["attrs"][regexp_key].match(row_to_match)
            if match:
                rule["attrs"]["match"] = match.groupdict()
                # FIXME: the ignore type is not used at all right now, but it does show up in ACLs sometimes.
                # The problem is that ACLs get merged, and ignores break everything. We need to figure out what to do.
                # At the moment ignore acl only works in filter-acl, since that one is self-contained and is applied
                # independently. In that case ignore rules are matched too and their specificity is counted
                # along with the normal ones; when an ignore rule is selected, the matched row is not let through
                metric = (
                    rule["attrs"]["prio"],
                    # Calculate how specific matched regex is for the row
                    # based on how many symbols they share
                    string_similarity(row, rule["attrs"][regexp_key].pattern),
                )
                item = (
                    metric,
                    (
                        (rule, (not is_global and regexp_key == "direct_regexp" and rule["type"] != "ignore")),
                        #       ^^^ is_cr_allowed ^^^    cr == children rules
                        {"is_reverse": (regexp_key == "reverse_regexp")},
                    ),
                    # ^^^ is_reverse ^^^
                )
                res.append(item)
    res.sort(key=operator.itemgetter(0), reverse=True)
    # Return (metric, item) pairs so callers can tell apart best matches from
    # less specific ones (see `match_row_to_acl` / `_aggregate_cant_delete`).
    return res


def _find_rules_matches(row: str, rules: Rules) -> list[_AclMatchItem]:
    matches: list[tuple[tuple[_AclRule, bool], _AclMatch, float]] = []
    for (raw_rule, rule), is_global in _rules_local_global(rules):
        if match := rule["attrs"]["regexp"].match(row):
            if rule["type"] == "ignore":
                return []
            matches.append(
                (
                    (rule, (not is_global)),
                    #       ^^^ is_cr_allowed
                    {"raw_rule": raw_rule, "rule": rule["rule"], "key": match.groups()},
                    string_similarity(row, rule["attrs"]["regexp"].pattern),
                )
            )
    matches.sort(key=lambda item: item[2], reverse=True)
    return [(item[0], item[1]) for item in matches]


def _select_match(matches: list[_AclMatchItem], rules: Rules) -> tuple[_AclMatch | None, Rules | None]:
    ((f_rule, is_f_cr_allowed), f_other) = matches[0]  # f == first
    if f_rule["type"] == "ignore":
        # At the moment this branch is only reachable from filter-acl
        return (None, None)

    # Merge all the children that matched
    local_children: dict[Any, Any] = odict()
    global_children: dict[Any, Any] = odict()
    if is_f_cr_allowed:
        for rule, is_cr_allowed in map(operator.itemgetter(0), matches):
            if is_cr_allowed:
                local_children = merge_dicts(local_children, rule["children"]["local"])
                # optional break on is_cr_allowed==False?
                global_children = merge_dicts(global_children, rule["children"]["global"])

    global_children = merge_dicts(global_children, rules["global"])

    children_rules = {
        "local": local_children,
        "global": global_children,
    }

    match = {"attrs": copy.deepcopy(f_rule["attrs"])}
    match.update(f_other)

    return match, children_rules


def _rules_local_global(rules: Rules) -> Iterator[tuple[tuple[str, _AclRule], bool]]:
    for raw_rule, rule in rules["local"].items():
        yield ((raw_rule, rule), False)
    for raw_rule, rule in rules["global"].items():
        yield ((raw_rule, rule), True)
