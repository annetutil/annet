from typing import Any

from annet.annlib.netdev.views.hardware import HardwareView
from annet.annlib.types import Op
from annet.rulebook import common


def remove(
    rule: dict[str, Any], key: tuple[str, ...], diff: common.DiffDict, hw: HardwareView, **kwargs: Any
) -> common.LogicResult:
    if hw.B4com.CS2148P and diff[Op.REMOVED]:
        rule_num = key[0].split()[0]
        yield (False, f"no sequence-num {rule_num}", None)
    else:
        yield from common.default(rule, key, diff, **kwargs)
