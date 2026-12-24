.. _Generator reference:

Generator
===============================================

Generators are the cornerstone of Annet. Each generator is responsible for generating part of the configuration.
A part must be as small as possible. This will reduce the complexity of a generator and increase the granularity of deployment.

Partial
----------------------

Useful for CLI-based configuration. Must inherit from PartialGenerator.

**acl** function filters out part of the configuration that this generator is responsible for. Also **acl** may filter more precise using Device object.
**run** returns configuration.
**acl** and **run** function are prefixed with device.hw.vendor. For example device with vendor huawei will have acl_huawei and run_huawei functions respectively.

.. code-block:: python

    class Ntp(PartialGenerator):
        def acl_huawei(self, _) -> str:
            return """
            ntp
            """

        def run_huawei(self, device):
            yield "ntp server disable"

Entire
----------------------

For file-based generator. Useful for Linux-based configuration. Must inherit from Entire.
**path** returns the path to the file, if the return value is an empty string, then the generator is not applicable for the device.
**reload** returns a command to reload the configuration. It is not applied if nothing has been changed.
**required_packages(device)** returns a ``frozenset`` of packages required for the device.
By default it returns ``REQUIRED_PACKAGES``; override the method for device-specific dependencies.
These dependencies are checked when ``--required-packages-check`` is enabled.

.. code-block:: python

    class Ntp(Entire):
        def path(self, device: Device) -> str:
            if device.hw.vendor == "PC":
                return "/etc/ntp.conf"

        def run(self, device: Device) -> Iterator[str]:
            return """
        restrict 127.0.0.1
        restrict ::1
        server 0.ru.pool.ntp.org iburst
        """

        def reload(self, _) -> str:
            return "systemctl restart ntpd"



JSON-fragment
----------------------

For cases where one file contains configurations for many services. Must inherit from JSONFragment.

.. code-block:: python

    class Dns(JSONFragment):
        def path(self, device: Device) -> str:
            if device.breed == "sonic":
                return "/etc/sonic/config_db.json"

        def acl(self, _) -> str:
            return "/DNS_NAMESERVER"

        def reload(self, device: Device) -> str:
            return "sudo config replace /etc/sonic/config_db.json && sudo config save -y"

        def run(self, device: Device):
            with self.block("DNS_NAMESERVER"):
                for dns_ip in device.ifaces.ips:
                    with self.block(dns_ip):
                        yield {}

When a generator stops producing a key it manages, Annet removes the key
from the resulting file. An explicit ``null`` in the fragment remains a JSON
``null``. Use ``%cant_delete`` to protect a path from deletion.

The SONiC example uses ``config replace``, which requires a complete target
file. Annet merges the fragment into the existing file before uploading it.
With ``config load``, omitted keys can remain in CONFIG_DB.

Content that no ``acl()`` pointer covers raises ``GeneratorError``, as
``PartialGenerator`` does for a command outside its ACL. The error names the
JSON pointers of the uncovered content. Like the ``PartialGenerator`` check, it
is skipped with ``--no-acl``, which applies the whole fragment. Set
``FATAL_ACL = False`` to let the ACL silently leave that content out of the
file instead::

    class Dns(JSONFragment):
        FATAL_ACL = False
