import itertools
from typing import List

from annet.generators import BaseGenerator
from annet.storage import Storage

from . import bof, hostname, lldp


def get_generators(store: Storage) -> List[BaseGenerator]:
    return list(
        itertools.chain.from_iterable(
            [
                bof.get_generators(store),
                hostname.get_generators(store),
                lldp.get_generators(store),
            ]
        )
    )
