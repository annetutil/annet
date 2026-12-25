from __future__ import annotations

import dataclasses
import importlib
import importlib.machinery
import os
import re
import textwrap
from collections import OrderedDict as odict
from collections.abc import Iterator
from types import ModuleType
from typing import Any, FrozenSet, Iterable, List, Optional, TypeVar, Union, cast

from contextlog import get_logger
from valkit.common import valid_string_list

from annet import patching, tracing
from annet.annlib.jsontools import JsonFragmentAcl, paths_outside_acl
from annet.annlib.rbparser.acl import compile_acl_text as compile_acl_text
from annet.annlib.rbparser.syntax import parse_raw_rule
from annet.cli_args import GenSelectOptions, ShowGeneratorsOptions
from annet.lib import get_context
from annet.storage import Device, Storage
from annet.tracing import tracing_connector
from annet.types import (
    GeneratorEntireResult as GeneratorEntireResult,
)
from annet.types import (
    GeneratorJSONFragmentResult as GeneratorJSONFragmentResult,
)
from annet.types import (
    GeneratorPartialResult as GeneratorPartialResult,
)
from annet.types import (
    GeneratorPartialRunArgs as GeneratorPartialRunArgs,
)
from annet.types import (
    GeneratorResult as GeneratorResult,
)
from annet.vendors import registry_connector, tabparser

from .annotate import AbstractAnnotateFormatter, annotate_formatter_connector
from .base import BaseGenerator as BaseGenerator
from .base import ParamsList as ParamsList
from .base import TextGenerator as TextGenerator
from .entire import BaseEntire as BaseEntire
from .entire import Entire as Entire
from .entire import MultiEntire as MultiEntire
from .exceptions import (
    GeneratorError as GeneratorError,
)
from .exceptions import (
    InvalidValueFromGenerator as InvalidValueFromGenerator,
)
from .exceptions import (
    NotSupportedDevice as NotSupportedDevice,
)
from .jsonfragment import JSONFragment as JSONFragment
from .partial import PartialGenerator as PartialGenerator
from .perf import GeneratorPerfMesurer
from .ref import RefGenerator as RefGenerator
from .result import RunGeneratorResult


# =====
DISABLED_TAG = "disable"


# =====
def get_list(args: ShowGeneratorsOptions) -> dict[str, dict[str, Any]]:
    if args.generators_context is not None:
        os.environ["ANN_GENERATORS_CONTEXT"] = args.generators_context
    return {
        cls.get_name(): {
            "type": cls.TYPE,
            "tags": set(cls.TAGS),
            "description": get_description(cls.get_source_class()),
        }
        for cls in _get_generators(get_context()["generators"], None)
    }


def get_description(gen_cls: type[BaseGenerator], name: str | None = None) -> str:
    return textwrap.dedent(
        " ".join(
            [
                (gen_cls.__doc__ or ""),
                (
                    "Disabled. Use '-g %s' to enable" % (name or gen_cls.__name__)
                    if DISABLED_TAG in gen_cls.TAGS
                    else ""
                ),
            ]
        )
    ).strip()


def validate_genselect(gens: GenSelectOptions, all_classes: Iterable[BaseGenerator]) -> None:
    _validate_aliases(gens, {alias for cls in all_classes for alias in cls.get_aliases()})


def _validate_aliases(gens: GenSelectOptions, all_aliases: set[str]) -> None:
    logger = get_logger()
    unknown_err = "Unknown generator alias %s"
    for gen_set in (gens.allowed_gens, gens.force_enabled):
        for alias in set(gen_set or ()) - all_aliases:
            logger.error(unknown_err, alias)
            raise Exception(unknown_err % alias)


@dataclasses.dataclass
class Generators:
    """Collection of various types of generators."""

    partial: List[PartialGenerator] = dataclasses.field(default_factory=list)
    entire: List[Entire] = dataclasses.field(default_factory=list)
    ref: List[RefGenerator] = dataclasses.field(default_factory=list)
    json_fragment: List[JSONFragment] = dataclasses.field(default_factory=list)
    # Unexpanded registrations are only present when listing without a device.
    multi_entire: list[MultiEntire] = dataclasses.field(default_factory=list)


def build_generators(storage: Storage, gens: GenSelectOptions, device: Optional[Device] = None) -> Generators:
    """Return generators that meet the gens filter conditions."""
    return build_generators_for_devices(storage, gens, [device])[device]


def build_generators_for_devices(
    storage: Storage, gens: GenSelectOptions, devices: Iterable[Device | None]
) -> dict[Device | None, Generators]:
    """Validate selectors across devices, since a file may exist on only one of them."""
    if gens.generators_context is not None:
        os.environ["ANN_GENERATORS_CONTEXT"] = gens.generators_context
    module_paths = get_context()["generators"]
    aliases: set[str] = set()
    result = {}
    for device in devices:
        registered = _get_generators(module_paths, storage, device)
        selected = _select_for_device(registered, gens, device, aliases)
        ref_generators = _get_ref_generators(module_paths, storage, device)
        result[device] = _group_generators(selected, ref_generators)
    _validate_aliases(gens, aliases)
    return result


def _select_for_device(
    registered: Iterable[BaseGenerator], gens: GenSelectOptions, device: Device | None, aliases: set[str]
) -> Iterator[BaseGenerator]:
    requested = gens.allowed_gens or gens.force_enabled or ()
    for gen in registered:
        aliases.update(gen.get_aliases())
        selected = _is_selected(gens, gen)
        if device is None or not isinstance(gen, MultiEntire):
            if selected:
                yield gen
            continue

        # A child can be requested directly, even if the parent is disabled.
        if not selected and not any(name.startswith(f"{gen.get_name()}:") for name in requested):
            continue
        try:
            children = list(gen.expand(device))
        except NotSupportedDevice:
            continue
        for child in children:
            aliases.update(child.get_aliases())
        yield from select_generators(gens, children)


def _group_generators(selected: Iterable[BaseGenerator], ref_generators: list[RefGenerator]) -> Generators:
    classes = sorted(selected, key=lambda x: x.get_name())
    partial = cast(List[PartialGenerator], [obj for obj in classes if obj.TYPE == "PARTIAL"])
    entire = [obj for obj in classes if isinstance(obj, Entire)]
    entire.sort(key=lambda x: x.prio, reverse=True)
    json_fragment = cast(List[JSONFragment], [obj for obj in classes if obj.TYPE == "JSON_FRAGMENT"])
    return Generators(
        partial=partial,
        entire=entire,
        multi_entire=[obj for obj in classes if isinstance(obj, MultiEntire)],
        json_fragment=json_fragment,
        ref=ref_generators,
    )


_G = TypeVar("_G", bound=BaseGenerator)


def filter_supported(gens: Iterable[_G], device: Device) -> list[_G]:
    """Drop generators that do not support the device.

    The single place where BaseGenerator.supports_device() is consulted.
    """
    logger = get_logger(host=device.hostname)
    result = []
    for gen in gens:
        try:
            supported = gen.supports_device(device)
        except NotSupportedDevice:
            supported = False
        if supported:
            result.append(gen)
        else:
            logger.debug("generator %s is not supported for device %s", gen, device.hostname)
    return result


@tracing.function
def run_partial_initial(device: Device) -> RunGeneratorResult:
    from .common.initial import InitialConfig

    tracing_connector.get().set_device_attributes(tracing_connector.get().get_current_span(), device)

    run_args = GeneratorPartialRunArgs(device)
    initial: list[PartialGenerator] = filter_supported([InitialConfig(storage=device.storage, do_run=True)], device)
    return run_partial_generators(initial, [], run_args)


@tracing.function
def run_partial_generators(
    gens: List["PartialGenerator"],
    ref_gens: List["RefGenerator"],
    run_args: GeneratorPartialRunArgs,
) -> RunGeneratorResult:
    logger = get_logger(host=run_args.device.hostname)
    tracing_connector.get().set_device_attributes(tracing_connector.get().get_current_span(), run_args.device)

    ret = RunGeneratorResult()
    if run_args.generators_context is not None:
        os.environ["ANN_GENERATORS_CONTEXT"] = run_args.generators_context

    for ref_gen in ref_gens:
        # RefMatcher stores the generator object itself (its API types the slot as ``type``).
        ret.ref_matcher.add(ref_gen.ref(run_args.device), cast("type", ref_gen))

    logger.debug("Generating selected PARTIALs ...")

    for gen in gens:
        try:
            result = _run_partial_generator(gen, run_args)
        except NotSupportedDevice as exc:
            logger.info("generator %s raised unsupported error: %r", gen, exc)
            continue

        if not result:
            continue

        ref_match = ret.ref_matcher.match(result.config)
        for matched_obj, groups in ref_match:
            # match yields back the stored generator objects (API types them as ``type``).
            matched_gen = cast("RefGenerator", matched_obj)
            gens.append(matched_gen.with_groups(groups))
            ret.ref_track.add(gen.__class__, matched_gen.__class__)

        ret.ref_track.config(gen.__class__, result.config)
        ret.add_partial(result)

    return ret


@tracing.function(name="run_partial_generator")
def _run_partial_generator(gen: "PartialGenerator", run_args: GeneratorPartialRunArgs) -> GeneratorPartialResult | None:
    logger = get_logger(generator=_make_generator_ctx(gen))
    device = run_args.device
    output = ""
    config: odict[str, Any] = odict()
    safe_config: odict[str, Any] = odict()

    if span := tracing_connector.get().get_current_span():
        tracing_connector.get().set_device_attributes(span, run_args.device)
        tracing_connector.get().set_dimensions_attributes(span, gen, run_args.device)
        span.set_attributes(
            {
                "use_acl": run_args.use_acl,
                "use_acl_safe": run_args.use_acl_safe,
                "generators_context": str(run_args.generators_context),
            }
        )

    with GeneratorPerfMesurer(gen, run_args=run_args) as pm:
        if not run_args.no_new:
            if gen.get_user_runner(device):
                logger.info("Generating PARTIAL ...")
            try:
                output = gen(device, run_args.annotate)
            except NotSupportedDevice:  # this exception must be passed up as-is
                raise
            except Exception as err:
                filename, lineno = gen.get_running_line()
                logger.error("Generator error in file '%s:%i'", filename, lineno)
                raise GeneratorError(
                    f"{gen} on {device.__class__.__name__}(id={device.id}, hostname={device.hostname})"
                ) from err

            fmtr = registry_connector.get().match(device.hw).make_formatter()

            try:
                config = tabparser.parse_to_tree(text=output, splitter=fmtr.split)
            except tabparser.ParserError as err:
                logger.exception("Parser error")
                raise GeneratorError from err

    acl = gen.acl(device) or ""
    rules = compile_acl_text(textwrap.dedent(acl), device.hw.vendor)
    acl_safe = gen.acl_safe(device) or ""
    safe_rules = compile_acl_text(textwrap.dedent(acl_safe), device.hw.vendor)

    if run_args.use_acl:
        try:
            with tracing_connector.get().start_as_current_span(
                "apply_acl", tracer_name=__name__, min_duration="0.01"
            ) as acl_span:
                tracing_connector.get().set_device_attributes(acl_span, run_args.device)
                config = patching.apply_acl(
                    config=config,
                    rules=rules,
                    fatal_acl=True,
                    with_annotations=run_args.annotate,
                )
            if run_args.use_acl_safe:
                with tracing_connector.get().start_as_current_span(
                    "apply_acl_safe", tracer_name=__name__, min_duration="0.01"
                ) as acl_safe_span:
                    tracing_connector.get().set_device_attributes(acl_safe_span, run_args.device)
                    safe_config = patching.apply_acl(
                        config=config,
                        rules=safe_rules,
                        fatal_acl=False,
                        with_annotations=run_args.annotate,
                    )
        except patching.AclError as err:
            logger.error("ACL error: generator is not allowed to yield this command: %s", err)
            raise GeneratorError from err
        except NotImplementedError as err:
            logger.error(str(err))
            raise GeneratorError from err

    assert pm.last_result is not None  # set when the GeneratorPerfMesurer context exits
    return GeneratorPartialResult(
        name=gen.__class__.__name__,
        tags=gen.TAGS,
        output=output,
        acl=acl,
        acl_rules=rules,
        acl_safe=acl_safe,
        acl_safe_rules=safe_rules,
        config=config,
        safe_config=safe_config,
        perf=pm.last_result,
    )


@tracing.function
def check_entire_generators_required_packages(
    gens: Iterable[Entire], device_packages: FrozenSet[str], device: Device
) -> List[str]:
    errors: List[str] = []
    for gen in gens:
        required_packages = gen.required_packages(device)
        if not required_packages.issubset(device_packages):
            missing = required_packages - device_packages
            missing_str = ", ".join("`{}'".format(pkg) for pkg in sorted(missing))
            if len(missing) == 1:
                errors.append("missing package {} required for {}".format(missing_str, gen))
            else:
                errors.append("missing packages {} required for {}".format(missing_str, gen))
    return errors


@tracing.function
def run_file_generators(
    gens: Iterable[Union["JSONFragment", "Entire"]],
    device: "Device",
    use_acl: bool = True,
) -> RunGeneratorResult:
    """Run generators that generate files or file parts."""
    ret = RunGeneratorResult()
    logger = get_logger(host=device.hostname)
    logger.debug("Generating selected ENTIREs and JSON_FRAGMENTs ...")
    for gen in gens:
        try:
            if isinstance(gen, Entire):
                entire_result = _run_entire_generator(gen, device)
                if entire_result:
                    ret.add_entire(entire_result)
            elif isinstance(gen, JSONFragment):
                json_fragment_result = _run_json_fragment_generator(gen, device, use_acl)
                if json_fragment_result:
                    ret.add_json_fragment(json_fragment_result)
            else:
                raise RuntimeError(f"Unknown generator class type: cls={gen.__class__} TYPE={gen.__class__.TYPE}")
        except NotSupportedDevice as exc:
            logger.info("generator %s raised unsupported error: %r", gen, exc)
            continue

    return ret


@tracing.function(min_duration="0.5")
def _run_entire_generator(gen: "Entire", device: "Device") -> GeneratorEntireResult | None:
    logger = get_logger(generator=_make_generator_ctx(gen))
    span = tracing_connector.get().get_current_span()
    if span:
        tracing_connector.get().set_device_attributes(span, device)
        tracing_connector.get().set_dimensions_attributes(span, gen, device)

    with GeneratorPerfMesurer(gen, trace_min_duration="0.5") as pm:
        path = gen.path(device)
        if not path:
            raise RuntimeError("entire generator should return non-empty path")

        logger.info("Generating ENTIRE ...")

        gen_output = gen(device)
        gen_reload = gen.get_reload_cmds(device)
        gen_is_safe = gen.is_safe(device)
        gen_prio = gen.prio

    assert pm.last_result is not None  # set when the GeneratorPerfMesurer context exits
    return GeneratorEntireResult(
        name=gen.get_name(),
        tags=gen.TAGS,
        path=path,
        output=gen_output,
        reload=gen_reload,
        prio=gen_prio,
        perf=pm.last_result,
        is_safe=gen_is_safe,
    )


def _make_generator_ctx(gen: BaseGenerator) -> str:
    return "%s.[%s]" % (gen.get_source_class().__module__, gen.get_name())


_JSON_FRAGMENT_ACL_PARAMS_SCHEME = {
    "cant_delete": {"validator": valid_string_list, "default": []},
}


def _normalize_json_fragment_acl(acl: str | list[str]) -> list[JsonFragmentAcl]:
    if not isinstance(acl, list):
        acl = [acl]
    result: list[JsonFragmentAcl] = []
    for raw in acl:
        pointer, params = parse_raw_rule(raw, _JSON_FRAGMENT_ACL_PARAMS_SCHEME)
        result.append(
            JsonFragmentAcl(
                pointer=pointer,
                cant_delete=tuple(params["cant_delete"]),
            )
        )
    return result


def _run_json_fragment_generator(
    gen: "JSONFragment",
    device: "Device",
    use_acl: bool = True,
) -> GeneratorJSONFragmentResult | None:
    logger = get_logger(generator=_make_generator_ctx(gen))

    with GeneratorPerfMesurer(gen) as pm:
        path = gen.path(device)
        if not path:
            raise RuntimeError("json fragment generator should return non-empty path")

        acl_item_or_list_of_items = gen.acl(device)
        safe_acl_item_or_list_of_items = gen.acl_safe(device)
        if not acl_item_or_list_of_items:
            raise RuntimeError("json fragment generator should return non-empty acl")
        acl = _normalize_json_fragment_acl(acl_item_or_list_of_items)
        acl_safe = _normalize_json_fragment_acl(safe_acl_item_or_list_of_items)

        logger.info("Generating JSON_FRAGMENT ...")

        # JSONFragment.__call__ may return a top-level list on fragment collision,
        # but the result model only stores the dict-shaped config.
        config = cast("dict[str, Any]", gen(device))
        if use_acl and gen.FATAL_ACL:
            outside = ", ".join(paths_outside_acl(config, acl))
            if outside:
                logger.error("ACL error: generator is not allowed to yield: %s", outside)
                raise GeneratorError(f"JSON fragment outside ACL: {outside}")
        reload_cmds = gen.get_reload_cmds(device)

    assert pm.last_result is not None  # set when the GeneratorPerfMesurer context exits
    return GeneratorJSONFragmentResult(
        name=gen.__class__.__name__,
        tags=gen.TAGS,
        path=path,
        acl=acl,
        acl_safe=acl_safe,
        config=config,
        reload=reload_cmds,
        perf=pm.last_result,
        reload_prio=gen.reload_prio,
        delete_with_null=gen.DELETE_WITH_NULL,
    )


def _get_generators(
    module_paths: Union[List[str], dict[str, Any]], storage: Storage | None, device: Optional[Device] = None
) -> List[BaseGenerator]:
    if isinstance(module_paths, dict):
        if device is None:
            module_paths = module_paths.get("default", [])
        else:
            modules = []
            seen = set()
            matched_property = None
            for prop, prop_modules in module_paths.get("per_device_property", {}).items():
                if getattr(device, prop, False) is True:
                    if matched_property is not None:
                        raise RuntimeError(
                            f"Device {device.hostname} is matched by more than one "
                            f"per_device_property: {matched_property} and {prop}"
                        )
                    matched_property = prop
                    for module in prop_modules:
                        if module not in seen:
                            modules.append(module)
                            seen.add(module)
            module_paths = modules or module_paths.get("default", [])
    res_generators: List[BaseGenerator] = []
    for module_path in module_paths:
        module = _load_gen_module(module_path)
        if hasattr(module, "get_generators"):
            generators: List[BaseGenerator] = module.get_generators(storage)
            res_generators += generators
    return res_generators


def _load_gen_module(module_path: str) -> ModuleType:
    try:
        module = importlib.import_module(module_path)
    except ModuleNotFoundError as e:
        try:  # maybe it's a path to module
            module_abs_path = os.path.abspath(module_path)
            module = importlib.machinery.SourceFileLoader(
                re.sub(r"[./]", "_", module_abs_path).strip("_"), module_abs_path
            ).load_module()
        except ModuleNotFoundError:
            raise e
    return module


def _get_ref_generators(module_paths: List[str], storage: Storage, device: Optional[Device]) -> List[RefGenerator]:
    if isinstance(module_paths, dict):
        module_paths = module_paths.get("default")
    res_generators: List[RefGenerator] = []
    for module_path in module_paths:
        module = _load_gen_module(module_path)
        if hasattr(module, "get_ref_generators"):
            res_generators += module.get_ref_generators(storage)
    return res_generators


def _is_selected(gens: GenSelectOptions, gen: BaseGenerator) -> bool:
    if isinstance(gen, RefGenerator):
        return False
    aliases = gen.get_aliases()
    if gens.excluded_gens and not aliases.isdisjoint(gens.excluded_gens):
        return False
    if gens.allowed_gens:
        return not aliases.isdisjoint(gens.allowed_gens)
    if DISABLED_TAG not in gen.TAGS:
        return True
    if gens.force_enabled:
        return not aliases.isdisjoint(gens.force_enabled)
    return gens.ignore_disabled


def select_generators(gens: GenSelectOptions, classes: Iterable[BaseGenerator]) -> Iterator[BaseGenerator]:
    return (gen for gen in classes if _is_selected(gens, gen))
