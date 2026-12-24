from __future__ import annotations

import dataclasses
import itertools
import os
import sys
import textwrap
import time
from collections import OrderedDict as odict
from collections.abc import Callable, Mapping
from operator import itemgetter
from typing import (
    Any,
    Dict,
    FrozenSet,
    Generator,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
    Union,
    cast,
)

import tabulate
from contextlog import get_logger

from annet import generators, implicit, patching, rulebook, tracing
from annet.annlib.netdev.views.hardware import HardwareView
from annet.annlib.rbparser.acl import compile_acl_text
from annet.cli_args import DeployOptions, GenOptions, ShowGenOptions
from annet.deploy import get_fetcher, scrub_config
from annet.filtering import Filterer
from annet.generators import (
    BaseGenerator,
    Entire,
    GeneratorError,
    JSONFragment,
    MultiEntire,
    NotSupportedDevice,
    PartialGenerator,
    RefGenerator,
)
from annet.lib import do_async, merge_dicts, percentile
from annet.output import output_driver_connector
from annet.storage import Device, Storage
from annet.tracing import tracing_connector
from annet.types import OldNewResult as OldNewResult
from annet.vendors import registry_connector, tabparser


# The output of all generators together.
# The value is the same as for the equivalent constant in the Checkist.
ALL_GENS = "_all_gens"


@dataclasses.dataclass
class DeviceGenerators:
    """Collections of various types of generators found for devices."""

    # map device fqdn to found partial generators
    partial: Dict[Any, List[PartialGenerator]] = dataclasses.field(default_factory=dict)

    # ref generators
    ref: Dict[Any, List[RefGenerator]] = dataclasses.field(default_factory=dict)

    # map device fqdn to found entire generators
    entire: Dict[Any, List[Entire]] = dataclasses.field(default_factory=dict)

    # map device fqdn to found json fragment generators
    json_fragment: Dict[Any, List[JSONFragment]] = dataclasses.field(default_factory=dict)

    # MultiEntire registrations for device-free listings only.
    multi_entire: list[MultiEntire] = dataclasses.field(default_factory=list)

    def iter_gens(self) -> Iterator[BaseGenerator]:
        """Iterate over generators."""
        for device_to_gens_of_the_same_type in (self.partial, self.entire, self.json_fragment):
            for gen_list in device_to_gens_of_the_same_type.values():
                for gen in gen_list:
                    yield gen
        yield from self.multi_entire

    def for_devices(self, devices: Iterable[Device]) -> "DeviceGenerators":
        """Select generators for the devices, dropping those that do not support a device."""
        result = DeviceGenerators()
        for device in devices:
            if device in self.partial:
                result.partial[device] = generators.filter_supported(self.partial[device], device)
            if device in self.ref:
                result.ref[device] = generators.filter_supported(self.ref[device], device)
            if device in self.entire:
                result.entire[device] = generators.filter_supported(self.entire[device], device)
            if device in self.json_fragment:
                result.json_fragment[device] = generators.filter_supported(self.json_fragment[device], device)
        return result

    def file_gens(self, device: Any) -> Iterator[Union[Entire, JSONFragment]]:
        """Iterate over generators that generate files or file parts."""
        yield from itertools.chain(
            self.entire.get(device, []),
            self.json_fragment.get(device, []),
        )

    def update(self, other: "DeviceGenerators") -> None:
        self.partial.update(other.partial)
        self.ref.update(other.ref)
        self.entire.update(other.entire)
        self.multi_entire.extend(other.multi_entire)
        self.json_fragment.update(other.json_fragment)


@dataclasses.dataclass
class OldNewDeviceContext:
    config: str
    args: GenOptions
    downloaded_files: Dict[Device, DeviceDownloadedFiles]
    failed_files: Dict[Device, Exception]
    running: dict[Device, str]
    failed_running: Dict[Device, Exception]
    no_new: bool
    stdin: Optional[Dict[str, Optional[str]]]
    add_annotations: bool
    add_implicit: bool
    do_files_download: bool
    gens: DeviceGenerators
    fetched_packages: dict[Device, frozenset[str]]
    failed_packages: Dict[Device, Exception]
    device_count: int
    do_print_perf: bool


@tracing.function
def _old_new_per_device(ctx: OldNewDeviceContext, device: Device, filterer: Filterer) -> OldNewResult:
    tracing_connector.get().set_device_attributes(tracing_connector.get().get_current_span(), device)

    start = time.monotonic()
    acl_rules = None
    acl_safe_rules = None
    old: dict[str, Any] = odict()
    safe_old: dict[str, Any] = odict()
    old_files = DeviceDownloadedFiles()
    new: dict[str, Any] = odict()
    safe_new: dict[str, Any] = odict()
    combined_perf: dict[str, Any] = {}
    partial_results: dict[str, generators.GeneratorPartialResult] = {}
    entire_results: dict[str, generators.GeneratorEntireResult] = {}
    implicit_rules: Optional[Dict[str, Any]] = None
    filter_acl_rules: Optional[Dict[str, Any]] = None
    old_json_fragment_files: dict[str, dict[str, Any] | None] = {}
    new_json_fragment_files: dict[str, tuple[Any, str | None]] = {}
    json_fragment_results: dict[str, generators.GeneratorJSONFragmentResult] = {}

    if not device.is_pc():
        try:
            text = _old_new_get_config_cli(ctx, device)
        except Exception as exc:
            return OldNewResult(device=device, err=exc)

        if text is None:
            return OldNewResult(
                device=device,
                err=Exception("could not read existing config (method: %s)" % ctx.config),
            )

        if not text and ctx.args.fail_on_empty_config:
            return OldNewResult(
                device=device,
                err=Exception("no existing config retrieved (method: %s)" % ctx.config),
            )

        old = odict()
        if ctx.config != "empty":
            old = tabparser.parse_to_tree(
                text=text,
                splitter=registry_connector.get().match(device.hw).make_formatter().split,
            )
        if not old:
            res = generators.run_partial_initial(device)
            old = res.config_tree()
            perf = res.perf_mesures()
            if ctx.args.profile and ctx.do_print_perf:
                _print_perf("INITIAL", perf)
        run_args = generators.GeneratorPartialRunArgs(
            device=device,
            use_acl=not ctx.args.no_acl,
            use_acl_safe=ctx.args.acl_safe,
            annotate=ctx.add_annotations,
            generators_context=ctx.args.generators_context,
            no_new=ctx.no_new,
        )
        res = generators.run_partial_generators(
            ctx.gens.partial[device],
            ctx.gens.ref[device],
            run_args,
        )
        partial_results = res.partial_results
        perf = res.perf_mesures()
        if ctx.no_new:
            new = odict()
            safe_new = odict()
        elif partial_results:
            # skip one gen with not supported device
            new = res.config_tree()
            safe_new = res.config_tree(safe=True)

        if ctx.args.profile:
            if ctx.do_print_perf:
                _print_perf("PARTIAL", perf)
            combined_perf.update(perf)

        implicit_rules = implicit.compile_rules(device)
        if ctx.add_implicit:
            # implicit.config is typed to accept OrderedDict; config_tree() returns a plain
            # dict at runtime, so bridge the invariant-mapping mismatch here.
            old = merge_dicts(old, implicit.config(cast("odict[str, Any]", old), implicit_rules))
            new = merge_dicts(new, implicit.config(cast("odict[str, Any]", new), implicit_rules))
            safe_new = merge_dicts(safe_new, implicit.config(cast("odict[str, Any]", safe_new), implicit_rules))

        if not ctx.args.no_acl:
            acl_rules = generators.compile_acl_text(res.acl_text(), device.hw.vendor)
            old = old and patching.apply_acl(old, acl_rules)

            new = patching.apply_acl(
                new,
                acl_rules,
                exclusive=not ctx.args.no_acl_exclusive,
                with_annotations=ctx.add_annotations,
            )
            if ctx.args.acl_safe:
                acl_safe_rules = generators.compile_acl_text(res.acl_safe_text(), device.hw.vendor)
                safe_old = old and patching.apply_acl(old, acl_safe_rules)
                safe_new = patching.apply_acl(
                    safe_new,
                    acl_safe_rules,
                    exclusive=not ctx.args.no_acl_exclusive,
                    with_annotations=ctx.add_annotations,
                )

        filter_acl_rules = build_filter_acl(filterer, device, ctx.stdin, ctx.args, ctx.config)
        if filter_acl_rules is not None:
            rb = rulebook.get_rulebook(device.hw)
            # apply_acl types rb as a plain dict; get_rulebook returns a Rulebook mapping.
            rb_dict = cast("dict[str, Any]", rb)
            old = old and patching.apply_acl(old, filter_acl_rules, fatal_acl=False, forbid_ordered=True, rb=rb_dict)
            new = patching.apply_acl(
                new,
                filter_acl_rules,
                fatal_acl=False,
                with_annotations=ctx.add_annotations,
                forbid_ordered=True,
                rb=rb_dict,
            )
    else:  # vendor == pc
        try:
            old_files = _old_new_get_config_files(ctx, device)
        except Exception as exc:
            return OldNewResult(device=device, err=exc)

    new_files = {}
    safe_new_files = {}
    safe_new_json_fragment_files = {}
    if not ctx.no_new:
        if device in ctx.fetched_packages:
            if ctx.args.required_packages_check:
                errors = generators.check_entire_generators_required_packages(
                    ctx.gens.entire[device], ctx.fetched_packages[device], device
                )
                if errors:
                    error_msg = "; ".join(errors)
                    get_logger(host=device.hostname).error(error_msg)
                    return OldNewResult(device=device, err=Exception(error_msg))
        res = generators.run_file_generators(
            ctx.gens.file_gens(device),
            device,
            use_acl=not ctx.args.no_acl,
        )

        entire_results = res.entire_results
        json_fragment_results = res.json_fragment_results

        new_files = res.new_files()

        filters = None
        if filters_text := build_filter_text(filterer, device, ctx.stdin, ctx.args, ctx.config):
            filters = filters_text.removesuffix("\n").split("\n")

        old_json_fragment_files = old_files.json_fragment_files.copy()
        new_json_fragment_files = res.new_json_fragment_files(
            old_json_fragment_files,
            use_acl=not ctx.args.no_acl,
            filters=filters,
        )

        if ctx.args.acl_safe:
            safe_new_files = res.new_files(safe=True)
            safe_new_json_fragment_files = res.new_json_fragment_files(
                old_json_fragment_files,
                use_acl=not ctx.args.no_acl,
                safe=True,
                filters=filters,
            )

    if ctx.args.profile:
        perf = res.perf_mesures()
        combined_perf[ALL_GENS] = {"total": time.monotonic() - start}
        combined_perf.update(perf)
        if ctx.do_print_perf:
            _print_perf("ENTIRE", perf)

    return OldNewResult(
        device=device,
        old=old,
        new=new,
        acl_rules=acl_rules,
        old_files=old_files.entire_files,
        new_files=new_files,
        partial_result=partial_results,
        entire_result=entire_results,
        old_json_fragment_files=old_json_fragment_files,
        new_json_fragment_files=new_json_fragment_files,
        json_fragment_result=json_fragment_results,
        implicit_rules=implicit_rules,
        perf=combined_perf,
        acl_safe_rules=acl_safe_rules,
        safe_old=safe_old,
        safe_new=safe_new,
        safe_new_files=safe_new_files,
        safe_new_json_fragment_files=safe_new_json_fragment_files,
        filter_acl_rules=filter_acl_rules,
    )


@dataclasses.dataclass
class DeviceDownloadedFiles:
    # map file path to file content for entire generators
    entire_files: dict[str, str | None] = dataclasses.field(default_factory=dict)

    # map file path to file content for json fragment generators
    json_fragment_files: dict[str, dict[str, Any] | None] = dataclasses.field(default_factory=dict)

    def is_empty(self) -> bool:
        return not self.entire_files and not self.json_fragment_files


def split_downloaded_files(
    device_flat_files: Mapping[str, str | None],
    gens: DeviceGenerators,
    device: Device,
) -> DeviceDownloadedFiles:
    """Split downloaded files per generator type: entire/json_fragment."""
    ret = DeviceDownloadedFiles()
    vendor = registry_connector.get().match(device.hw)

    for gen in gens.file_gens(device):
        filepath = gen.path(device)
        if filepath is not None and filepath in device_flat_files:
            content = device_flat_files[filepath]
            if isinstance(gen, Entire):
                ret.entire_files[filepath] = content

            elif isinstance(gen, JSONFragment):
                if content is not None:  # file exists
                    try:
                        ret.json_fragment_files[filepath] = vendor.deserialize_json_fragment(
                            device.hw, filepath, content
                        )

                    except Exception as exc:
                        raise GeneratorError(
                            f"failed to parse file {filepath!r} from generator {gen.get_name()}"
                        ) from exc

                else:
                    ret.json_fragment_files[filepath] = None

    return ret


def split_downloaded_files_multi_device(
    flat_downloaded_files: dict[Device, dict[str, str | None]],
    gens: DeviceGenerators,
    devices: list[Device],
) -> dict[Device, DeviceDownloadedFiles]:
    """Split downloaded files per generator type: entire/json_fragment."""
    return {
        device: split_downloaded_files(flat_downloaded_files[device], gens, device)
        for device in devices
        if device in flat_downloaded_files
    }


# ====
@tracing.function
def old_new(
    args: GenOptions,
    config: str,
    loader: "Loader",
    filterer: Filterer,
    current_state: "CurrentState",
    add_implicit: bool = True,
    add_annotations: bool = False,
    stdin: dict[str, str | None] | None = None,
    device_ids: list[int] | None = None,
    no_new: bool = False,
    do_files_download: bool = False,
    do_print_perf: bool = True,
) -> Iterator[OldNewResult]:
    if device_ids is None:
        devices = loader.devices
    else:
        devices = [loader.get_device(device_id) for device_id in device_ids]

    gens = loader.resolve_gens(devices)

    if stdin is None:
        stdin = args.stdin(filter_acl=args.filter_acl, config=config)

    fetched_packages: dict[Device, frozenset[str]] = {}
    failed_packages: dict[Device, Any] = {}
    if do_files_download and config == "running":
        files_to_download = _get_files_to_download(devices, gens)
        devices_with_files = [device for device in devices if device in files_to_download]
        fetcher = get_fetcher()
        fetched_packages, failed_packages = do_async(fetcher.fetch_packages(devices_with_files), new_thread=True)

    ctx = OldNewDeviceContext(
        config=config,
        args=args,
        downloaded_files=split_downloaded_files_multi_device(current_state.downloaded_files, gens, devices),
        failed_files=current_state.failed_files,
        running=current_state.running,
        failed_running=current_state.failed_running,
        no_new=no_new,
        stdin=stdin,
        add_annotations=add_annotations,
        add_implicit=add_implicit,
        do_files_download=do_files_download,
        gens=gens,
        fetched_packages=fetched_packages,
        failed_packages=failed_packages,
        device_count=len(devices),
        do_print_perf=do_print_perf,
    )
    for device in devices:
        logger = get_logger(host=device.hostname)
        try:
            result = _old_new_per_device(ctx, device, filterer)
        except patching.AclNotExclusiveError as err:
            logger.error("ACL error: more than one acl rules matches to this command: %s", err)
            raise GeneratorError from err
        if result is not None:
            yield result


@tracing.function
def old_raw(
    args: GenOptions,
    loader: Loader,
    config: str,
    current_state: "CurrentState",
    stdin: dict[str, str | None] | None = None,
) -> Iterable[Tuple[Device, Union[str, Dict[str, str | None]]]]:
    device_gens = loader.resolve_gens(loader.devices)
    if stdin is None:
        stdin = args.stdin(filter_acl=args.filter_acl, config=config)
    ctx = OldNewDeviceContext(
        config=config,
        args=args,
        downloaded_files=split_downloaded_files_multi_device(
            current_state.downloaded_files, device_gens, loader.devices
        ),
        failed_files=current_state.failed_files,
        running=current_state.running,
        failed_running=current_state.failed_running,
        stdin=stdin,
        do_files_download=True,
        device_count=len(loader.devices),
        no_new=True,
        add_annotations=False,
        add_implicit=False,
        gens=DeviceGenerators(),
        fetched_packages={},
        failed_packages={},
        do_print_perf=True,
    )
    for device in loader.devices:
        if not device.is_pc():
            device_config = _old_new_get_config_cli(ctx, device)
            if device_config is None:
                continue
            yield device, scrub_config(device_config, device.breed)
        else:
            files = _old_new_get_config_files(ctx, device)
            if files.entire_files:
                yield device, files.entire_files
            if files.json_fragment_files:
                vendor = registry_connector.get().match(device.hw)
                yield (
                    device,
                    {
                        path: vendor.serialize_json_fragment(device.hw, path, cast("dict[str, Any]", data))
                        for path, data in files.json_fragment_files.items()
                    },
                )


@tracing.function
def worker(
    device_id: int,
    args: ShowGenOptions,
    stdin: dict[str, str | None] | None,
    loader: "Loader",
    filterer: Filterer,
) -> Generator[Tuple[str, str, bool], None, None]:
    span = tracing_connector.get().get_current_span()
    if span:
        span.set_attribute("device.id", device_id)

    for res in old_new(
        args,
        config="/dev/null",
        loader=loader,
        filterer=filterer,
        current_state=CurrentState(),
        add_implicit=False,
        add_annotations=args.annotate,
        stdin=stdin,
        device_ids=[device_id],
    ):
        new = res.get_new(args.acl_safe)
        new_files = res.get_new_files(args.acl_safe)
        new_file_fragments = res.get_new_file_fragments(args.acl_safe)
        output_driver = output_driver_connector.get()
        device = res.device
        if new is None:
            continue
        for entire_path, (entire_data, _) in sorted(new_files.items(), key=itemgetter(0)):
            yield (output_driver.entire_config_dest_path(device, entire_path), entire_data, False)

        vendor = registry_connector.get().match(device.hw)
        for path, (data, _) in sorted(new_file_fragments.items(), key=itemgetter(0)):
            dumped_data = vendor.serialize_json_fragment(device.hw, path, data)
            yield (output_driver.entire_config_dest_path(device, path), dumped_data, False)
        # Consider result of partial run empty and create an empty dest file
        # only if there are some acl rules that has been matched.
        # Otherwise treat it as if no supported generators have been found.
        if args.no_acl or res.get_acl_rules(args.acl_safe):
            orderer = patching.Orderer.from_hw(device.hw)
            yield (
                output_driver.cfg_file_names(device)[0],
                format_config_blocks(orderer.order_config(cast("dict[str, Any]", new)), device.hw, args.indent),
                False,
            )


@dataclasses.dataclass
class DeviceFilesToDownload:
    entire: List[str] = dataclasses.field(default_factory=list)
    json_fragment: List[str] = dataclasses.field(default_factory=list)


@tracing.function
def _get_files_to_download(devices: list[Device], gens: DeviceGenerators) -> dict[Device, list[str] | Exception]:
    files_to_download: dict[Device, list[str] | Exception] = {}
    for device in devices:
        paths = set()
        try:
            for generator in gens.file_gens(device):
                try:
                    path = generator.path(device)
                    if path:
                        paths.add(path)
                except NotSupportedDevice:
                    continue
        except Exception as exc:
            files_to_download[device] = exc
            continue
        if paths:
            files_to_download[device] = sorted(paths)
    return files_to_download


def _print_perf(gen_type: str, perf: dict[str, dict[str, Any]]) -> None:
    print(file=sys.stderr)
    print(
        tabulate.tabulate(
            [
                (
                    (gen if not method else None),
                    (method or "." * 30),
                    (sum(map(itemgetter("time"), stat)) if stat else None),
                    (min(map(itemgetter("time"), stat)) if stat else None),
                    (percentile(stat, 0.95, itemgetter("time")) if stat else None),
                    (max(map(itemgetter("time"), stat)) if stat else None),
                    (len(stat) if stat else None),
                    (
                        len(list(filter(lambda item: item in ["call", "disk_write"], map(itemgetter("op"), stat))))
                        if stat
                        else None
                    ),
                )
                for (gen, gen_perf) in sorted(
                    perf.items(),
                    key=(lambda item: item[1]["total"]),
                    reverse=True,
                )
                for (method, stat) in sorted(
                    [(None, [{"time": gen_perf["total"], "op": None}])] + list(gen_perf["rt"].items()),
                    key=(lambda item: sum(map(itemgetter("time"), item[1]))),
                    reverse=True,
                )
            ],
            [gen_type + "-Generator", "RT", "Total", "Min", "95%", "Max", "Calls", "Direct"],
            tablefmt="orgtbl",
            floatfmt=".4f",
        ),
        file=sys.stderr,
    )
    print(file=sys.stderr)


def build_filter_text(
    filterer: Filterer,
    device: Device,
    stdin: dict[str, str | None] | None,
    args: GenOptions,
    config: str,
) -> str | None:
    filter_acl_text: str | None = None
    if args.filter_acl:
        assert stdin is not None
        filter_acl_text = stdin["filter_acl"]
        if filter_acl_text is None:
            if os.path.isdir(args.filter_acl):
                filename = os.path.join(config, "%s.acl" % device.hostname)
            else:
                filename = args.filter_acl
            with open(filename) as fh:
                filter_acl_text = fh.read()

    if args.filter_ifaces:
        filter_acl_text = filter_acl_text + "\n" if filter_acl_text else ""
        filter_acl_text += filterer.for_ifaces(device, args.filter_ifaces)

    if args.filter_peers:
        filter_acl_text = filter_acl_text + "\n" if filter_acl_text else ""
        filter_acl_text += filterer.for_peers(device, args.filter_peers)

    if args.filter_policies:
        filter_acl_text = filter_acl_text + "\n" if filter_acl_text else ""
        filter_acl_text += filterer.for_policies(device, args.filter_policies)
    return filter_acl_text


def build_filter_acl(
    filterer: Filterer,
    device: Device,
    stdin: dict[str, str | None] | None,
    args: GenOptions,
    config: str,
) -> dict[str, Any] | None:
    filter_acl_text = build_filter_text(filterer, device, stdin, args, config)
    if filter_acl_text is not None:
        return compile_acl_text(
            textwrap.dedent(filter_acl_text),
            device.hw.vendor,
            allow_ignore=True,
        )
    return None


def _existing_cfg_file_name(config_dir: str, device: Device) -> Optional[str]:
    cfg_files = output_driver_connector.get().cfg_file_names(device)
    last: Optional[str] = None
    for cfg_file in cfg_files:
        filename = os.path.join(config_dir, cfg_file)
        last = filename
        if os.path.exists(filename):
            return filename
    return last


def format_config_blocks(config: dict[str, Any], hw: HardwareView, indent: str, _level: int = 0) -> str:
    formatter = registry_connector.get().match(hw).make_formatter(indent=indent)
    return formatter.join(config)


def format_files(files: dict[str, str]) -> str:
    lines: list[str] = []
    for path in sorted(files):
        lines.extend(
            (
                "# %s" % path,
                files[path],
            )
        )
    return "\n".join(lines)


def find_files_relative(path: str) -> Generator[str, None, None]:
    """Recursively find the files in path and return their paths relative to path"""
    root_abs_path = os.path.abspath(path)
    for dirpath, _dirnames, filenames in os.walk(path):
        for filename in filenames:
            full_path = os.path.join(dirpath, filename)
            yield os.path.relpath(full_path, root_abs_path)


def load_pc_config(path: str, set_root: bool = False) -> Dict[str, str]:
    """Pick up the locally stored config files for whiteboxes"""
    ret: Dict[str, str] = {}
    for relative_cfg_path in find_files_relative(path):
        with open(os.path.join(path, relative_cfg_path)) as cfg_file:
            text = cfg_file.read()
        if set_root:
            relative_cfg_path = os.path.join("/", relative_cfg_path)
        ret[relative_cfg_path] = text
    return ret


@tracing.function
def _old_new_get_config_cli(ctx: OldNewDeviceContext, device: Device) -> str | None:
    if ctx.config == "empty":
        text = ""
    elif ctx.config == "running":
        running_text = ctx.running.get(device)
        if running_text is None:
            exc = ctx.failed_running.get(device) or Exception("I can't get device config and I don't know why")
            get_logger(host=device.hostname).error("config error %r", exc)
            raise exc
        text = running_text
    elif ctx.config == "-":
        assert ctx.stdin is not None
        stdin_text = ctx.stdin["config"]
        assert stdin_text is not None
        text = stdin_text
        if ctx.device_count > 1:
            raise ValueError("stdin config can not be used with multiple devices")
    else:
        if os.path.isdir(ctx.config):
            filename = _existing_cfg_file_name(ctx.config, device)
        else:
            filename = ctx.config
        assert filename is not None
        try:
            with open(filename) as fh:
                text = fh.read()
        except Exception as exc_info:
            if not ctx.args.fail_on_empty_config and isinstance(exc_info, FileNotFoundError):
                return ""
            if ctx.device_count > 1:
                get_logger(host=device.hostname).error(str(exc_info))
                return None
            raise
    return text


@tracing.function
def _old_new_get_config_files(ctx: OldNewDeviceContext, device: Device) -> DeviceDownloadedFiles:
    old_files = DeviceDownloadedFiles()

    for attr in ("failed_files", "failed_running", "failed_packages"):
        if device in getattr(ctx, attr):
            exc = getattr(ctx, attr).get(device)
            exc = exc or Exception(f"I can't get device {attr[len('failed_') :]} and I don't know why")
            get_logger(host=device.hostname).error(str(exc))
            raise exc

    if ctx.do_files_download:
        if ctx.config == "empty":
            return old_files
        if ctx.config == "running":
            old_files_running = ctx.downloaded_files.get(device)
            if not old_files_running:
                return old_files
            old_files = old_files_running
        elif os.path.exists(ctx.config):
            # try to find config in subdirectory: <ctx.config>/<device_name>.cfg/
            config_path = _existing_cfg_file_name(ctx.config, device)
            if config_path is None:
                # if subdir does not exist, assume the whole dir is our config
                config_path = ctx.config
            if not os.path.isdir(config_path):
                get_logger(host=device.hostname).error("I can't find device files in %s", config_path)
                return old_files
            old_files = split_downloaded_files(load_pc_config(config_path, True), ctx.gens, device)
        else:
            raise NotImplementedError("pc and not running or path")
    return old_files


@tracing.function
def _old_resolve_gens(args: GenOptions, storage: Storage, devices: Iterable[Device]) -> DeviceGenerators:
    per_device_gens = DeviceGenerators()
    device_list: list[Device | None] = list(devices) or [None]  # get all generators if no devices provided
    for device, gens in generators.build_generators_for_devices(storage, args, device_list).items():
        per_device_gens.partial[device] = gens.partial
        per_device_gens.entire[device] = gens.entire
        per_device_gens.multi_entire.extend(gens.multi_entire)
        per_device_gens.json_fragment[device] = gens.json_fragment
        per_device_gens.ref[device] = gens.ref
    return per_device_gens


class Loader:
    def __init__(
        self,
        *storages: Storage,
        args: GenOptions,
        no_empty_warning: bool = False,
    ) -> None:
        self._args = args
        self._storages = storages
        self._no_empty_warning = no_empty_warning
        self._devices_map: Dict[Any, Device] = {}
        self._gens: DeviceGenerators = DeviceGenerators()

        self._preload()

    def _preload(self) -> None:
        with tracing_connector.get().start_as_current_span("Resolve devices"):
            for storage in self._storages:
                devices = storage.make_devices(
                    self._args.query,
                    preload_neighbors=True,
                    use_mesh=not self._args.no_mesh,
                    preload_extra_fields=True,
                )

                for device in devices:
                    self._devices_map[device.id] = device

                self._gens.update(_old_resolve_gens(self._args, storage, devices))
        if not devices and not self._no_empty_warning:
            get_logger().error("No devices found for %s", self._args.query)
            return

    @property
    def device_fqdns(self) -> Dict[Any, str]:
        return {device_id: d.fqdn for device_id, d in self._devices_map.items()}

    def get_device(self, device_id: Any) -> Device:
        if device_id not in self._devices_map:
            raise KeyError(f"Unknown device with id {device_id}")
        return self._devices_map[device_id]

    @property
    def device_ids(self) -> List[Any]:
        return list(self._devices_map)

    @property
    def devices(self) -> List[Device]:
        if self._devices_map:
            return list(self._devices_map.values())
        return []

    def resolve_gens(self, devices: Iterable[Device]) -> DeviceGenerators:
        return self._gens.for_devices(devices)

    def iter_all_gens(self) -> Iterator[BaseGenerator]:
        return self._gens.iter_gens()


@dataclasses.dataclass
class CurrentState:
    running: dict[Device, str] = dataclasses.field(default_factory=dict)
    failed_running: dict[Device, Exception] = dataclasses.field(default_factory=dict)
    downloaded_files: dict[Device, dict[str, str | None]] = dataclasses.field(default_factory=dict)
    failed_files: dict[Device, Exception] = dataclasses.field(default_factory=dict)


async def get_current_state(
    config: str,
    devices: List[Device],
    gens: DeviceGenerators,
    do_files_download: bool,
    processes: int = 1,
    max_slots: int = 0,
) -> CurrentState:
    if config != "running":
        return CurrentState()

    fetcher = get_fetcher()
    running, failed_running = await fetcher.fetch(
        devices,
        processes=processes,
        max_slots=max_slots,
    )
    downloaded_files: dict[Device, dict[str, str | None]] = {}
    failed_files: dict[Device, Exception] = {}
    if do_files_download:
        files_to_download = _get_files_to_download(devices, gens)
        devices_with_files = [device for device in devices if device in files_to_download]
        if devices_with_files:
            downloaded_files, failed_files = await fetcher.fetch(
                devices_with_files,
                files_to_download=files_to_download,
                processes=processes,
                max_slots=max_slots,
            )

    return CurrentState(
        running=running,
        failed_running=failed_running,
        downloaded_files=downloaded_files,
        failed_files=failed_files,
    )
