import logging
import os
from importlib.metadata import version
from tempfile import TemporaryDirectory

import click
from click import ClickException, echo
from riptide.config.document.config import Config
from riptide.config.files import riptide_main_config_file
from riptide.engine.loader import load_engine
from riptide.util import get_riptide_version_raw
from riptide_proxy import LOGGER_NAME
from riptide_proxy.privileges import drop_privileges
from riptide_proxy.server.starter import run_proxy
from riptide_proxy.ssl_key import create_keys

# Configure logger
logging.basicConfig()
logger = logging.getLogger(LOGGER_NAME)


def print_version():
    echo(f"riptide_lib: {get_riptide_version_raw()}")
    echo(f"riptide_proxy: {version('riptide-proxy')}")


@click.command(name="riptide_proxy")
@click.option(
    "--user",
    "-u",
    default=os.environ.get("SUDO_USER"),
    help="Only on POSIX systems when running as root: "
    "Specify user configuration to use. Ignored otherwise. "
    "Defaults to environment variable SUDO_USER",
)
@click.option("--version", is_flag=True, help="Print version and exit.")
@click.option(
    "--loglevel",
    "-l",
    type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR", "FATAL", "CRITICAL"]),
    default="INFO",
    help="Log level. Default: INFO",
)
def main(user, loglevel, version=False):
    """
    HTTP and Websocket Reverse Proxy for Riptide Projects.

    See the documentation at https://riptide-docs.readthedocs.io/
    """

    logger.setLevel(logging.getLevelName(loglevel))

    # Version flag
    if version:
        print_version()
        exit()

    # Set privileges and drop back to user level
    try:
        if os.getuid() == 0:
            if not user:
                raise ClickException("--user parameter required when running as root.")
            logger.info(f"Was running as root. Changing user to {user}.")
            drop_privileges(user)
    except AttributeError:
        # Windows. Ignore.
        pass

    # Read system config
    try:
        config_path = riptide_main_config_file()
        system_config = Config.from_yaml(config_path)
        # Remove the hooks from the base configuration, since there are (currently)
        # no proxy hooks anyway, and this way we don't have to process them.
        if system_config.internal_contains("hooks"):
            system_config.internal_delete("hooks")
        system_config.validate()
        system_config.freeze()
    except FileNotFoundError as e:
        raise ClickException("Main config file not found. Run riptide config-edit-user.") from e
    except Exception as e:
        raise ClickException(f"Error reading configuration: {e}") from e

    # Read engine
    try:
        engine = load_engine(system_config["engine"])
        system_config.load_performance_options(engine)
    except NotImplementedError as ex:
        raise ClickException("Unknown engine specified in configuration.") from ex

    with TemporaryDirectory() as temp_dir:
        # Load SSL
        ssl_options = None
        if system_config["proxy"]["ports"]["https"]:
            try:
                pem_file = create_keys(temp_dir, system_config["proxy"]["url"])
            except (ValueError, OSError) as e:
                raise ClickException(f"Failed to set up the SSL certificate: {e}") from e
            ssl_options = {
                "certfile": pem_file,
                "keyfile": pem_file,
            }

        # Run Proxy
        run_proxy(
            system_config,
            engine,
            http_port=system_config["proxy"]["ports"]["http"],
            https_port=system_config["proxy"]["ports"]["https"],
            ssl_options=ssl_options,
        )


if __name__ == "__main__":
    main()
