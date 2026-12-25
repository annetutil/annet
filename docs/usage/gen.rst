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


MultiEntire
----------------------

Use ``MultiEntire`` when several files share the same generation logic.
Register one instance in ``get_generators``. Annet calls ``paths(device)`` for
each device. Inside ``paths()``, you can inspect the device's hostname, hardware
or interfaces to choose file paths and parameters. Yield nothing to skip a device.

In this example, ``paths()`` checks ``device.hw.PC`` and looks up services by
``device.hostname``. On ``host1`` it generates web and DNS configs. On ``host2``
it generates only the web config, using port 8080.

.. code-block:: python

    from annet.generators import MultiEntire


    class Services(MultiEntire):
        TAGS = ["services"]
        ENSURE_END_NEWLINE = True
        SERVICES = {
            "host1": {"web": 80, "dns": 53},
            "host2": {"web": 8080},
        }

        def paths(self, device):
            if not device.hw.PC:
                return
            for name, port in self.SERVICES.get(device.hostname, {}).items():
                yield f"/etc/{name}.conf", {"name": name, "port": port}

        def run(self, device, name, port):
            yield f"host={device.hostname}"
            yield f"port={port}"

        def reload(self, device, name, port):
            return f"systemctl reload {name}"


    def get_generators(storage):
        return [Services(storage)]

For each ``(path, params)`` pair, Annet passes the same device and unpacks
``params`` as keyword arguments to ``run`` and the optional ``reload``.
For ``host2``, Annet calls ``run(device, name="web", port=8080)``.

``MultiEntire`` and ``Entire`` share template helpers and settings through ``BaseEntire``.
Annet creates one ``Entire`` generator per file, named ``ClassName:/full/path``.
Each uses the parent's tags, priority, package requirements and safety settings.
Use the parent name or a tag to select all its files.
``annet show generators`` lists the parent. Supply a device to see the individual
names you can use with ``-g``, ``-G`` and ``--force-enabled``. Copy the names as
shown, since characters such as commas and spaces are percent-encoded.

.. code-block:: bash

    annet show generators host1
    annet gen -g Services:/etc/web.conf host1
    annet gen -g services -G Services:/etc/dns.conf host1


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
            return "sudo config load -y && sudo config save -y"

        def run(self, device: Device):
            with self.block("DNS_NAMESERVER"):
                for ip in device.ifaces.ips:
                    with self.block(dns_ip):
                        yield {}

An object the generator stops producing is written back as an explicit ``null``
rather than dropped from the file. ``sudo config load -y`` merges the file into
CONFIG_DB, and SONiC only deletes a table or an entry that is present with a
``null`` value — a key that is simply absent stays in redis. Hash fields are not
deletable this way at all, so those are dropped as before.

Set ``DELETE_WITH_NULL = False`` if the file's consumer replaces it wholesale
and the nulls would just be noise::

    class Dns(JSONFragment):
        DELETE_WITH_NULL = False

Content that no ``acl()`` pointer covers raises ``GeneratorError``, as
``PartialGenerator`` does for a command outside its ACL. The error names the
JSON pointers of the uncovered content. Like the ``PartialGenerator`` check, it
is skipped with ``--no-acl``, which applies the whole fragment. Set
``FATAL_ACL = False`` to let the ACL silently leave that content out of the
file instead::

    class Dns(JSONFragment):
        FATAL_ACL = False
