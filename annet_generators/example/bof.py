from collections.abc import Iterator
from typing import Any, List

from annet.generators import BaseGenerator, PartialGenerator
from annet.storage import Storage


class Bof(PartialGenerator):
    """
    Nokia SR OS keeps the boot options in a separate configuration region, "bof". It is a root block of its own
    (next to "configure", which generators emit without a wrapper), so it is generated as "bof { ... }".

    The ACL is what makes annet manage a part of the region: everything outside of it is invisible to the diff,
    so it is never deleted. The management interface address, the image and the config locations are deliberately
    left out - a wrong value there cuts the device off. Do not use a catch-all ACL (~) for this region.

    The containers are marked %cant_delete: when this generator stops producing a block, annet deletes only the
    managed leaves, not the whole container ("delete /bof console" would remove the unmanaged leaves as well).
    """

    TAGS = ["mgmt", "bof"]

    def acl_nokia(self, _: Any) -> str:
        return """
            bof                                 %cant_delete
                console
                    wait-time
                router "management"
                    static-routes
                        route ::/0
                            next-hop
        """

    def run_nokia(self, device: Any) -> Iterator[str | tuple[str, str]]:
        with self.block("bof"):
            with self.block("console"):
                yield "wait-time", "5"
            with self.block("router", self.literal("management")):
                with self.block("static-routes"):
                    with self.block("route", "::/0"):
                        yield "next-hop", "2001:db8::1"


def get_generators(store: Storage) -> List[BaseGenerator]:
    return [
        Bof(store),
    ]
