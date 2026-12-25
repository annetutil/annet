import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from annet import cli, generators
from annet.cli_args import GenOptions, GenSelectOptions, ShowGeneratorsOptions
from annet.gen import Loader, _get_files_to_download
from annet.generators import BaseEntire, Entire, MultiEntire, NotSupportedDevice, build_generators, run_file_generators
from annet.storage import Device, Query, Storage


class Services(MultiEntire):
    """Service configuration."""

    TAGS = ["services"]
    ENSURE_END_NEWLINE = True
    prio = 200

    def paths(self, device):
        for name, port in device.services.items():
            yield f"/etc/{name}.conf", {"name": name, "port": port}

    def run(self, device, name, port):
        yield self.mako("${device.hostname}")
        yield name, port

    def reload(self, device, name, port):
        return f"reload {device.hostname} {name} {port}"

    def is_safe(self, device):
        return True

    def required_packages(self, device):
        return frozenset({device.hostname})


def get_generators(storage):
    return [Services(storage)]


@pytest.fixture(autouse=True)
def generator_module(monkeypatch):
    monkeypatch.setattr(generators, "get_context", lambda: {"generators": [__name__]})


@pytest.fixture
def device():
    dev = Mock(spec=Device, hostname="host", services={"web": 80, "dns": 53})
    dev.hw.PC = True
    dev.hw.soft = "Linux"
    return dev


def test_distinct_generator_apis():
    registered = build_generators(Mock(spec=Storage), GenSelectOptions())
    assert registered.entire == []
    (parent,) = registered.multi_entire
    assert isinstance(parent, BaseEntire)
    assert isinstance(parent, MultiEntire)
    assert not isinstance(parent, Entire)
    assert not callable(parent)
    assert not hasattr(parent, "path")
    assert not hasattr(parent, "get_reload_cmds")
    assert Services.get_aliases() == {"Services", "services"}


def test_generated_files(device):
    storage = Mock(spec=Storage)
    gens = build_generators(storage, GenSelectOptions(), device)
    assert gens.multi_entire == []
    assert [g.get_name() for g in gens.entire] == ["Services:/etc/dns.conf", "Services:/etc/web.conf"]
    for gen in gens.entire:
        assert isinstance(gen, Entire)
        assert not isinstance(gen, MultiEntire)
        assert gen.get_source_class() is Services
        assert gen.storage is storage
        assert gen.prio == 200
        assert gen.required_packages(device) == {"host"}

    result = run_file_generators(gens.entire, device)
    assert result.new_files(safe=True) == {
        "/etc/dns.conf": ("host\ndns 53\n", "reload host dns 53"),
        "/etc/web.conf": ("host\nweb 80\n", "reload host web 80"),
    }
    assert result.entire_results["/etc/web.conf"].tags == ["services"]
    assert set(result.perf_mesures()) == {"Services:/etc/dns.conf", "Services:/etc/web.conf"}


def test_per_file_state_and_settings(device):
    class Stateful(Services):
        ALLOW_NONE = True

        def run(self, device, name, port):
            self.service = name
            return "setting=None"

        def reload(self, device, name, port):
            return f"reload {self.service}"

    web, dns = Stateful(Mock(spec=Storage)).expand(device)
    assert web(device) == "setting=None\n"
    assert dns(device) == "setting=None\n"
    assert web.reload(device) == "reload web"
    assert dns.reload(device) == "reload dns"


def test_device_support_delegates_to_parent(device, monkeypatch):
    monkeypatch.setattr(Services, "supports_device", lambda self, device: False)
    gens = build_generators(Mock(spec=Storage), GenSelectOptions(), device)
    assert generators.filter_supported(gens.entire, device) == []


def test_single_file_still_renders_templates(device):
    class Single(Entire):
        def path(self, device):
            return "/etc/hostname"

        def run(self, device):
            return self.mako("${device.hostname}")

    gen = Single(Mock(spec=Storage))
    assert isinstance(gen, BaseEntire)
    assert gen.get_source_class() is Single
    assert run_file_generators([gen], device).new_files() == {"/etc/hostname": ("host", "")}


@pytest.mark.parametrize(
    "options,expected",
    [
        ({"allowed_gens": ["Services"]}, ["dns", "web"]),
        ({"allowed_gens": ["services"]}, ["dns", "web"]),
        ({"allowed_gens": ["Services:/etc/web.conf"]}, ["web"]),
        ({"excluded_gens": ["Services:/etc/web.conf"]}, ["dns"]),
        ({"excluded_gens": ["Services"]}, []),
    ],
)
def test_select_files(device, options, expected):
    gens = build_generators(Mock(spec=Storage), GenSelectOptions(**options), device)
    assert [gen.path(device) for gen in gens.entire] == [f"/etc/{name}.conf" for name in expected]


def test_disabled(device, monkeypatch):
    monkeypatch.setattr(Services, "TAGS", ["disable"])
    storage = Mock(spec=Storage)
    assert not build_generators(storage, GenSelectOptions(), device).entire
    selected = build_generators(storage, GenSelectOptions(force_enabled=["Services:/etc/web.conf"]), device)
    assert [gen.path(device) for gen in selected.entire] == ["/etc/web.conf"]


@pytest.mark.parametrize("tags,options", [(["disable"], {}), ([], {"excluded_gens": ["Services"]})])
def test_unselected_parent_does_not_evaluate_paths(device, monkeypatch, tags, options):
    monkeypatch.setattr(Services, "TAGS", tags)
    paths = Mock()
    monkeypatch.setattr(Services, "paths", paths)
    assert not build_generators(Mock(spec=Storage), GenSelectOptions(**options), device).entire
    paths.assert_not_called()


def test_cli_separators_in_path(device):
    device.services = {"a, b": 100}
    name = "Services:/etc/a%2C%20b.conf"
    gens = build_generators(Mock(spec=Storage), GenSelectOptions(allowed_gens=[name]), device)
    assert [gen.get_name() for gen in gens.entire] == [name]
    assert gens.entire[0].path(device) == "/etc/a, b.conf"


def test_per_device_selection_and_downloads(device):
    other = Mock(spec=Device, hostname="other", services={"dns": 53})
    storage = Mock(spec=Storage)
    storage.make_devices.return_value = [other, device]
    args = GenOptions(query=Mock(spec=Query), allowed_gens=["Services:/etc/web.conf"])
    loader = Loader(storage, args=args)
    gens = loader.resolve_gens(loader.devices)
    assert gens.entire[other] == []
    assert _get_files_to_download(loader.devices, gens) == {device: ["/etc/web.conf"]}
    with pytest.raises(Exception, match="Unknown generator alias Services:/etc/missing.conf"):
        Loader(storage, args=GenOptions(args, allowed_gens=["Services:/etc/missing.conf"]))


@pytest.mark.parametrize("with_device", [True, False])
def test_show_generators(device, with_device, monkeypatch, capsys):
    storage = Mock(spec=Storage)
    storage.make_devices.return_value = [device] if with_device else []
    args = ShowGeneratorsOptions(format="json", query=Mock(spec=Query))
    loader = Loader(storage, args=GenOptions(args), no_empty_warning=True)
    monkeypatch.setattr(cli, "get_loader", lambda *args: nullcontext(loader))
    cli.show_generators(args)
    shown = json.loads(capsys.readouterr().out)
    expected = ["Services:/etc/dns.conf", "Services:/etc/web.conf"] if with_device else ["Services"]
    assert [entry["name"] for entry in shown] == expected
    for entry in shown:
        assert entry["type"] == "ENTIRE"
        assert entry["description"] == "Service configuration."
        assert entry["module"] == __name__


def test_no_files(device, monkeypatch):
    device.services = {}
    options = GenSelectOptions(allowed_gens=["Services"])
    assert not build_generators(Mock(spec=Storage), options, device).entire
    monkeypatch.setattr(Services, "paths", Mock(side_effect=NotSupportedDevice))
    assert not build_generators(Mock(spec=Storage), options, device).entire


def test_optional_reload_and_reused_params(device):
    class Files(MultiEntire):
        def paths(self, device):
            params = {}
            for name in ["one", "two"]:
                params["name"] = name
                yield f"/etc/{name}/settings", params

        def run(self, device, name):
            return name

    device.hw.soft = "SONiC"
    children = list(Files(Mock(spec=Storage)).expand(device))
    result = run_file_generators(children, device)
    assert result.new_files() == {
        f"/etc/{name}/settings": (name, f"/usr/bin/etckeeper commitreload /etc/{name}/settings")
        for name in ["one", "two"]
    }
