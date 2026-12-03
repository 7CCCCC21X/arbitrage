import json
import logging
import os

import pytest

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


def load_fixture(name):
    with open(os.path.join(FIXTURES, name), "r", encoding="utf-8") as f:
        return json.load(f)


class FakeClock:
    """可以手动拨动的时钟，测试里用它代替真实时间。"""

    def __init__(self, start=10_000.0):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def gamma_event():
    return load_fixture("gamma_event.json")


@pytest.fixture(autouse=True)
def _clean_logger_and_env(monkeypatch):
    # 命令行测试会改 logger 的设置、会从 .env 读密钥，这里保证每个测试都从干净状态开始
    logger = logging.getLogger("polytrigger")

    def reset_logger():
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        logger.propagate = True
        logger.setLevel(logging.DEBUG)

    reset_logger()
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET"):
        monkeypatch.delenv(name, raising=False)
    yield
    reset_logger()
    for name in ("BINANCE_API_KEY", "BINANCE_API_SECRET"):
        os.environ.pop(name, None)  # load_env_file 是直接写 os.environ 的
