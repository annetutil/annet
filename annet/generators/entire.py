from __future__ import annotations

import pkgutil
import types
from collections.abc import Iterable, Iterator, Mapping
from copy import copy
from typing import Any, FrozenSet, List, Optional
from urllib.parse import quote

from annet.lib import flatten, mako_render
from annet.storage import Device, Storage

from .base import NONE_SEARCHER, BaseGenerator, _filter_str
from .exceptions import InvalidValueFromGenerator


_EntireOutput = str | Iterable[str | tuple[Any, ...]] | None


class BaseEntire(BaseGenerator):
    """Settings, device policies and template helpers shared by file generators."""

    TYPE = "ENTIRE"
    TAGS: List[str] = []
    REQUIRED_PACKAGES: FrozenSet[str] = frozenset()
    ENSURE_END_NEWLINE = False

    def __init__(self, storage: Storage) -> None:
        self.storage = storage
        # among the generators for the same path, the one with the higher prio wins
        if not hasattr(self, "prio"):
            self.prio = 100
        self._mako_device: Device | None = None

    def required_packages(self, device: Device) -> FrozenSet[str]:
        """Override to select required packages for a device."""
        return self.REQUIRED_PACKAGES

    def is_safe(self, device: Device) -> bool:
        """Output gen results when --acl-safe flag is used"""
        return False

    def read(self, path: str) -> str:
        data = pkgutil.get_data(__name__, path)
        assert data is not None
        return data.decode()

    def mako(self, text: str, **kwargs: Any) -> str:
        return mako_render(text, dedent=True, device=self._mako_device, **kwargs)


class Entire(BaseEntire):
    def supports_device(self, device: Device) -> bool:
        return bool(self.path(device))

    def path(self, device: Device) -> Optional[str]:
        raise NotImplementedError("Required PATH for ENTIRE generator")

    def run(self, device: Device) -> _EntireOutput:
        raise NotImplementedError

    def reload(self, device: Device) -> Optional[str]:  # pylint: disable=unused-argument
        return None

    def get_reload_cmds(self, device: Device) -> str:
        ret = self.reload(device) or ""
        path = self.path(device)
        if (
            path
            and device.hw.PC
            and device.hw.soft.startswith(
                ("Cumulus", "SwitchDev", "SONiC"),
            )
        ):
            parts = []
            if ret:
                parts.append(ret)
            parts.append("/usr/bin/etckeeper commitreload %s" % path)
            return "\n".join(parts)
        return ret

    def __call__(self, device: Device) -> str:
        self._mako_device = device
        parts = []
        run_res = self.run(device)
        if isinstance(run_res, str):
            run_res = (run_res,)
        if run_res is None or not isinstance(run_res, (tuple, types.GeneratorType)):
            raise Exception("generator %s returns %s" % (self.get_name(), type(run_res)))

        for text in run_res:
            if isinstance(text, tuple):
                text = " ".join(map(_filter_str, flatten(text)))
            if not self.ALLOW_NONE and NONE_SEARCHER.search(text):
                raise InvalidValueFromGenerator("Found 'None' in yield result: %s" % text)
            parts.append(text)

        ret = "\n".join(parts)
        if self.ENSURE_END_NEWLINE and not ret.endswith("\n"):
            ret += "\n"

        return ret


class MultiEntire(BaseEntire):
    """Generate an Entire for each (file path, keyword arguments) pair on a device."""

    def paths(self, device: Device) -> Iterable[tuple[str, Mapping[str, Any]]]:
        """Use the current device to choose files. Yield (path, kwargs) for each file.

        Annet passes the device and keyword arguments to run and reload.
        Yield nothing to skip this device.
        """
        raise NotImplementedError

    def run(self, device: Device, *args: Any, **params: Any) -> _EntireOutput:
        raise NotImplementedError

    def reload(self, device: Device, *args: Any, **params: Any) -> str | None:
        return None

    def expand(self, device: Device) -> Iterator[Entire]:
        for path, params in self.paths(device):
            if path:
                yield _MultiEntireFile(self, path, params)


class _MultiEntireFile(Entire):
    """Bind one path and its arguments to the single-file execution API."""

    def __init__(self, parent: MultiEntire, path: str, params: Mapping[str, Any]) -> None:
        super().__init__(parent.storage)
        # Keep per-file state set by run available to the matching reload.
        self._parent = copy(parent)
        self._path = path
        self._params = dict(params)
        self.prio = parent.prio
        self.TAGS = parent.TAGS
        self.ALLOW_NONE = parent.ALLOW_NONE
        self.ENSURE_END_NEWLINE = parent.ENSURE_END_NEWLINE
        self.REQUIRED_PACKAGES = parent.REQUIRED_PACKAGES

    def get_source_class(self) -> type[MultiEntire]:
        return type(self._parent)

    def __repr__(self) -> str:
        return f"<{self.get_name()}>"

    # Only this internal adapter has a different name for each instance.
    def get_name(self) -> str:  # type: ignore[override]
        # Commas and whitespace separate CLI selectors.
        return f"{self._parent.get_name()}:{quote(self._path, safe='/@:+')}"

    def get_aliases(self) -> set[str]:  # type: ignore[override]
        return self._parent.get_aliases() | {self.get_name()}

    def supports_device(self, device: Device) -> bool:
        return self._parent.supports_device(device)

    def required_packages(self, device: Device) -> FrozenSet[str]:
        return self._parent.required_packages(device)

    def is_safe(self, device: Device) -> bool:
        return self._parent.is_safe(device)

    def path(self, device: Device) -> str:
        return self._path

    def run(self, device: Device) -> _EntireOutput:
        self._parent._mako_device = device
        return self._parent.run(device, **self._params)

    def reload(self, device: Device) -> str | None:
        return self._parent.reload(device, **self._params)
