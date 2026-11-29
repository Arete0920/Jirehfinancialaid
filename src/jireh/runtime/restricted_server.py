"""Pinned Gunicorn launcher/config for one restricted HTTPS surface per process.

Start only on a separately authorized target with external configuration:
    python -m jireh.runtime.restricted_server customer
    python -m jireh.runtime.restricted_server operator
This launcher does not grant writable admission or certify the TLS endpoint.
"""
import argparse
from importlib.metadata import PackageNotFoundError, version
import ipaddress
import os
from pathlib import Path
import ssl
import stat
import sys
from urllib.parse import urlsplit

from .config import RuntimeConfigurationError, _required
from .restricted_config import SETTINGS_MODULES, _external_path, read_restricted_config


# Gunicorn loads this explicit module rather than a cwd gunicorn.conf.py.
secure_scheme_headers = {}
forwarder_headers = ""
accesslog = None
errorlog = "-"
proxy_protocol = False
reload = False
preload_app = False
daemon = False
raw_env = []


def ssl_context(config, default_ssl_context_factory):
    context = default_ssl_context_factory()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _bind(source):
    value = _required(source, "JIREH_BIND")
    try:
        parsed = urlsplit("//" + value)
        address, port = ipaddress.ip_address(parsed.hostname), parsed.port
        host = f"[{address}]" if address.version == 6 else str(address)
        if port is None or not 0 < port <= 65535 or value != f"{host}:{port}":
            raise ValueError()
    except ValueError:
        raise RuntimeConfigurationError("JIREH_BIND requires one explicit literal IP address and port") from None
    return value


def _tls_paths(source):
    certificate = _external_path(source, "JIREH_TLS_CERTFILE")
    private_key = _external_path(source, "JIREH_TLS_KEYFILE")
    try:
        cert_meta, key_meta = certificate.stat(), private_key.stat()
        if (not stat.S_ISREG(cert_meta.st_mode) or not 0 < cert_meta.st_size <= 65536
                or not stat.S_ISREG(key_meta.st_mode) or not 0 < key_meta.st_size <= 16384
                or key_meta.st_uid != os.geteuid()
                or stat.S_IMODE(key_meta.st_mode) not in (0o400, 0o600)):
            raise OSError()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        # A callable prevents an interactive password prompt for encrypted PEMs.
        context.load_cert_chain(str(certificate), str(private_key), password=lambda: "")
    except (OSError, ValueError):
        raise RuntimeConfigurationError("External TLS certificate and private process-owned key must load together") from None
    return str(certificate), str(private_key)


def server_command(surface, *, env=None):
    """Build argv without secrets; never install or substitute an application server."""
    source = dict(os.environ if env is None else env)
    if surface not in SETTINGS_MODULES:
        raise RuntimeConfigurationError("Choose exactly one restricted surface")
    if source.get("GUNICORN_CMD_ARGS"):
        raise RuntimeConfigurationError("GUNICORN_CMD_ARGS is forbidden for the restricted launcher")
    try:
        installed = version("gunicorn")
    except PackageNotFoundError:
        installed = None
    if installed != "27.0.1":
        raise RuntimeConfigurationError("Hash-locked Gunicorn 27.0.1 is required")
    source["DJANGO_SETTINGS_MODULE"] = SETTINGS_MODULES[surface]
    read_restricted_config(surface=surface, env=source)
    bind = _bind(source)
    certificate, private_key = _tls_paths(source)
    root = Path(__file__).resolve().parents[3]
    application = ("jireh.runtime.restricted_wsgi:application" if surface == "customer"
                   else "jireh.runtime.restricted_operator_wsgi:application")
    return [
        sys.executable, "-m", "gunicorn", "--config", "python:jireh.runtime.restricted_server",
        "--chdir", str(root), "--pythonpath", str(root / "src"),
        "--bind", bind, "--workers", "1", "--worker-class", "sync", "--http-parser", "python",
        "--no-control-socket", "--forwarded-allow-ips", "", "--error-logfile", "-",
        "--certfile", certificate, "--keyfile", private_key, application,
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("surface", choices=tuple(SETTINGS_MODULES))
    args = parser.parse_args()
    try:
        command = server_command(args.surface)
    except RuntimeConfigurationError as error:
        parser.error(str(error))
    environment = dict(os.environ)
    environment["DJANGO_SETTINGS_MODULE"] = SETTINGS_MODULES[args.surface]
    os.execve(sys.executable, command, environment)


if __name__ == "__main__":
    main()
