"""Both ways to search: ripgrep and Python."""

from __future__ import annotations

import asyncio
import shutil

import pytest

from karox6.tools.ripgrep import ripgrep


@pytest.fixture(params=["python", "rg"])
def backend(request, monkeypatch):
    # The temporary workspace may sit inside the checkout; treat it as non-git
    # except in the test that explicitly initializes its own repository.
    if not request.node.name.startswith("test_glob_gitignore"):
        monkeypatch.setattr("karox6.tools.globs._git_ls_files", lambda root: None)
    if request.param == "python":
        monkeypatch.setenv("KAROX_NO_RG", "1")
    else:
        monkeypatch.delenv("KAROX_NO_RG", raising=False)
        if not shutil.which("rg"):
            pytest.skip("ripgrep unavailable")
    ripgrep.cache_clear()
    yield request.param
    ripgrep.cache_clear()


def call(tool, ctx, **args):
    return asyncio.run(tool.run(args, ctx))
