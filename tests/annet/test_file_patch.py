from pathlib import Path
from unittest.mock import patch

import pytest

from annet import api, cli_args, patching
from annet.hardware import hardware_connector
from annet.rulebook.patching import compile_patching_text


def test_file_patch_skips_removed_xpl_children_but_file_diff_keeps_them(tmp_path: Path) -> None:
    old, new = tmp_path / "old.cfg", tmp_path / "new.cfg"
    old.write_text(
        "xpl route-filter obsolete\n  if community matches-any example then\n    approve\n  endif\nend-filter\n"
    )
    new.write_text("")
    pair = str(old), str(new)
    hw = hardware_connector.get().make_hw("Huawei", "")

    with patch.object(patching, "make_diff", wraps=patching.make_diff) as make_diff:
        result = list(api.file_patch_worker(pair, cli_args.FilePatchOptions(hw=hw, indent="  ")))
        assert result == [("new.cfg", "undo xpl route-filter obsolete", False)]
        assert make_diff.call_args.args[0] == {"xpl route-filter obsolete": {}}

    args = cli_args.FileDiffOptions(hw=hw, indent="  ", no_color=True)
    [(name, diff, _)] = api.file_diff_worker(pair, args)
    assert name == "new.cfg"
    assert "if community matches-any example then" in diff
    assert "approve" in diff


@pytest.mark.parametrize(
    "modifier",
    ["%logic=annet.rulebook.common.permanent", "%diff_logic=annet.rulebook.common.ordered_diff", "%ignore_case"],
)
def test_preserve_removed_blocks_with_non_default_rules(modifier: str) -> None:
    rb = {"patching": compile_patching_text(f"block * {modifier}\n    ~", "huawei")}
    old = {"block example": {"child": {}}}
    assert patching.prune_removed_blocks(old, {}, rb) == {"block example": {"child": {}}}


def test_only_removed_top_level_blocks_are_pruned() -> None:
    rb = {"patching": compile_patching_text("block *\n    ~", "huawei")}
    old = {"block keep": {"child": {}}, "block remove": {"child": {}}}
    new = {"block keep": {}}

    assert patching.prune_removed_blocks(old, new, rb) == {"block keep": {"child": {}}, "block remove": {}}
    assert old["block remove"] == {"child": {}}


@pytest.mark.parametrize(
    "modifier",
    [
        "%logic=annet.rulebook.common.permanent",
        "%diff_logic=annet.rulebook.common.ordered_diff",
        "%global %diff_logic=annet.rulebook.common.ordered_diff",
    ],
)
def test_preserve_removed_blocks_with_nested_handlers(modifier: str) -> None:
    rules = f"block *\n    nested *\n        child * {modifier}"
    rb = {"patching": compile_patching_text(rules, "huawei")}
    old = {"block example": {"nested item": {"child value": {}}}}
    result = patching.prune_removed_blocks(old, {}, rb)
    assert result["block example"] == {"nested item": {"child value": {}}}
