"""
End to end for the Nokia "bof" region: running config -> generators' ACL -> diff -> patch -> deploy commands.
The ACL of a generator is what makes annet manage a part of the config, bof is not special in this.
"""

import textwrap
from types import SimpleNamespace

import pytest

from annet import deploy, lib, patching, rulebook
from annet.annlib.rbparser.acl import compile_acl_text
from annet.vendors import registry_connector, tabparser
from annet_generators.example import bof, hostname

from .. import make_hw_stub


RUNNING = textwrap.dedent("""
    # TiMOS-C-24.10.R2-1 cpm/x86hops64 Nokia 7750 SR Copyright (c) 2000-2025 Nokia.

    configure {
        system {
            name "old"
        }
    }

    # Finished 2021-11-18T06:28:55.2+00:00

    # TiMOS-C-24.10.R2-1 cpm/x86hops64 Nokia 7750 SR Copyright (c) 2000-2025 Nokia.

    bof {
        configuration {
            primary-location "cf3:\\config.cfg"
        }
        console {
            wait-time 3
        }
        image {
            primary-location "cf3:\\TiMOS-SR-24.10.R2-1"
        }
        router "management" {
            interface "management" {
                cpm active {
                    ipv6 {
                        ipv6-address 2001:db8::a
                        prefix-length 64
                    }
                }
            }
            static-routes {
                route ::/0 {
                    next-hop 2001:db8::9
                }
            }
        }
    }

    # Finished 2021-11-18T06:28:55.7+00:00
""")

SAME_AS_GENERATED = RUNNING.replace("wait-time 3", "wait-time 5").replace("2001:db8::9", "2001:db8::1")


def make_patch(generators, running=RUNNING, extra_acl=""):
    hw = make_hw_stub("nokia")
    device = SimpleNamespace(id=1, hostname="r1", hw=hw)
    formatter = registry_connector.get().match(hw).make_formatter(indent="")
    storage = SimpleNamespace(flush_perf=lambda: None)

    new, acl = {}, extra_acl
    for gen_cls in generators:
        gen = gen_cls(storage)
        new = lib.merge_dicts(new, tabparser.parse_to_tree(gen(device), formatter.split))
        acl += gen.acl(device)
    rules = compile_acl_text(textwrap.dedent(acl), "nokia")
    old = patching.apply_acl(tabparser.parse_to_tree(running, formatter.split), rules)
    new = patching.apply_acl(new, rules)

    rb = rulebook.get_rulebook(hw)
    pre = patching.make_pre(patching.make_diff(old, new, rb, [rules]))
    patch_tree = patching.make_patch(pre=pre, rb=rb, hw=hw, add_comments=False)
    return "".join("%s\n" % cmd for cmd in deploy.apply_deploy_rulebook(hw, formatter.cmd_paths(patch_tree)))


def test_bof_is_not_touched_without_its_acl(ann_connectors):
    # a generator that knows nothing about bof: the running bof is invisible to the diff
    assert make_patch([hostname.Hostname]) == textwrap.dedent("""\
        edit-config private
        delete /configure system name
        /configure system name "r1"
        commit
        exit all
        quit-config
    """)


def test_bof_generator_changes_only_what_its_acl_names(ann_connectors):
    # wait-time and the default route are managed, the mgmt address and the image/config locations are not
    assert make_patch([hostname.Hostname, bof.Bof]) == textwrap.dedent("""\
        edit-config private
        delete /configure system name
        /configure system name "r1"
        commit
        exit all
        quit-config
        edit-config bof private
        delete /bof console wait-time
        delete /bof router "management" static-routes route ::/0 next-hop
        /bof console wait-time 5
        /bof router "management" static-routes route ::/0 next-hop 2001:db8::1
        commit
        exit all
        quit-config
        admin save bof
    """)


def test_bof_in_sync_gives_empty_patch(ann_connectors):
    assert make_patch([bof.Bof], running=SAME_AS_GENERATED) == ""


class NoBof(bof.Bof):
    """The generator is there, but it produces nothing for this device"""

    def run_nokia(self, device):
        return iter(())


def test_generator_without_output_does_not_delete_the_region(ann_connectors):
    # the managed containers are deleted, never the "bof" root itself (not a configure element)
    assert make_patch([NoBof]) == textwrap.dedent("""\
        edit-config bof private
        delete /bof console
        delete /bof router "management"
        commit
        exit all
        quit-config
        admin save bof
    """)


def test_region_root_is_never_deleted(ann_connectors):
    # an ACL that shows the root row only, with nothing generated: "delete /configure bof" would be garbage
    assert make_patch([hostname.Hostname], extra_acl="bof\n").count("bof") == 0


def test_container_delete_hides_unmanaged_leaves(ann_connectors):
    # the container is not %cant_delete, so it is deleted as a whole when the generator stops producing it
    class NoConsole(bof.Bof):
        def run_nokia(self, device):
            with self.block("bof"):
                with self.block("router", self.literal("management")):
                    with self.block("static-routes"):
                        with self.block("route", "::/0"):
                            yield "next-hop", "2001:db8::9"

    running = RUNNING.replace("wait-time 3\n", "wait-time 3\n            other-leaf 1\n")
    patch = make_patch([NoConsole], running=running)
    assert "delete /bof console\n" in patch
    assert "wait-time" not in patch and "other-leaf" not in patch
