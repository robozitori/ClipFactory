import logging
from app.core.paths import app_data_dir


def configure_logging() -> None:
    logging.basicConfig(filename=app_data_dir() / "clipfactory.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
