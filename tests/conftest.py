"""全局测试夹具。

v4.3.6 的生活线（social/life.py）会给任何「Core 没给数据」的空 body 补一句她自己
生活里的小事。大量既有用例在断言「Core 派生链到底产出了什么」，生活线一插进来，
精确断言就会被多出来的那一句打乱——那些用例测的不是生活线。

所以默认关掉；要测生活线本身的文件（tests/test_life.py）在自己的 autouse fixture
里再打开。
"""
import atexit
import os
import shutil
import tempfile

import pytest


def _redirect_tempdir_if_needed():
    """DSH 沙箱里的 Python 可能因系统临时目录不可写而回退到 cwd。

    回退时 `tempfile.mkdtemp()` 会把临时目录建在插件根目录（变成几千个 `tmp*`
    残留，还会被误打进包）。只在确实回退到 cwd 时改到插件内 `.pytest_tmp/`
    并在进程退出时删掉，正常环境保持系统临时目录不变。
    """
    cwd = os.path.abspath(os.getcwd())
    try:
        current = os.path.abspath(tempfile.gettempdir())
    except Exception:
        current = ""
    if current != cwd:
        return
    plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    target = os.path.join(plugin_root, ".pytest_tmp", f"pid{os.getpid()}")
    os.makedirs(target, exist_ok=True)
    tempfile.tempdir = target
    atexit.register(shutil.rmtree, target, ignore_errors=True)


_redirect_tempdir_if_needed()


@pytest.fixture(autouse=True)
def _disable_life_line(monkeypatch):
    from social import life

    monkeypatch.setattr(life, "LIFE_ENABLED", False)
