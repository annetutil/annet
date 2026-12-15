from typing import Any

from annet.annlib.command import Command, CommandList
from annet.annlib.netdev.views.hardware import HardwareView


# the bof region has its own candidate datastore, entered with "edit-config bof private"
BOF_EDIT_CMD = "edit-config bof private"


def apply(hw: HardwareView, do_commit: bool, do_finalize: bool, **_: Any) -> tuple[CommandList, CommandList]:
    """The bof region is edited in its own session and saved separately ("admin save bof")"""
    before, after = CommandList(), CommandList()

    before.add_cmd(Command(BOF_EDIT_CMD))
    if do_commit:
        after.add_cmd(Command("commit", timeout=30, read_timeout=30))
    after.add_cmd(Command("exit all"))
    after.add_cmd(Command("quit-config"))
    if do_finalize:
        after.add_cmd(Command("admin save bof"))

    return before, after
