from unittest import mock

from annet import gen
from annet.generators import NotSupportedDevice


class _Gen:
    def __init__(self, supported, path="/etc/x"):
        self._supported = supported
        self._path = path

    def supports_device(self, device):
        if isinstance(self._supported, Exception):
            raise self._supported
        return self._supported

    def path(self, device):
        return self._path


def test_for_devices_drops_unsupported_generators():
    dev, other = mock.Mock(), mock.Mock()
    ok = [_Gen(True) for _ in range(4)]
    gens = gen.DeviceGenerators(
        partial={dev: [ok[0], _Gen(False)], other: [_Gen(False)]},
        ref={dev: [ok[1], _Gen(NotSupportedDevice())]},
        entire={dev: [ok[2], _Gen(False), _Gen(NotSupportedDevice())]},
        json_fragment={dev: [ok[3], _Gen(False)]},
    )

    res = gens.for_devices([dev])

    assert res.partial == {dev: [ok[0]]}
    assert res.ref == {dev: [ok[1]]}
    assert res.entire == {dev: [ok[2]]}
    assert res.json_fragment == {dev: [ok[3]]}


def test_get_files_to_download_ignores_unsupported_generators():
    dev = mock.Mock()
    gens = gen.DeviceGenerators(
        entire={dev: [_Gen(True, "/etc/enabled"), _Gen(False, "/etc/disabled")]},
    ).for_devices([dev])

    assert gen._get_files_to_download([dev], gens) == {dev: ["/etc/enabled"]}
