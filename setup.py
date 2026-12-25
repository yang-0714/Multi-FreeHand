from pathlib import Path

from setuptools import setup

from multi_freehand.runtime.plugin_deps import bundled_python_dependencies

ROOT = Path(__file__).resolve().parent

setup(install_requires=bundled_python_dependencies(ROOT / "plugins") + ["hnswlib"])
