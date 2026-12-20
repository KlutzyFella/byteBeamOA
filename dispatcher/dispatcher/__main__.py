import logging
import signal
import threading

from .config import Config
from .worker import Dispatcher


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    Dispatcher(Config.from_env(), stop).run()


if __name__ == "__main__":
    main()
