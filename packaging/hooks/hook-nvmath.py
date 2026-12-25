"""What GPU factorization needs in the packaged application: nvmath-python and the CUDA bindings.

Most of these packages is compiled code, whose imports PyInstaller cannot read. So their modules
are collected whole, with the modules of the standard library that the compiled code imports, the
metadata that they read their versions from, and the C++ runtime that their wheels for Windows
carry. The libraries of NVIDIA that they load (cuDSS, cuBLAS, NVRTC) are not collected here: the
build puts them into the packaged application afterwards, from wheels whose hashes it checks
(packaging/stage.py).
"""

from importlib.machinery import EXTENSION_SUFFIXES
from importlib.metadata import distribution, version
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

DISTRIBUTIONS = ("nvmath-python", "cuda-bindings", "cuda-core", "cuda-pathfinder")
# Where a wheel for Windows keeps the libraries that it brings along, beside its package.
CARRIED = {"cuda-bindings": "cuda_bindings.libs", "cuda-core": "cuda_core.libs"}
# Imported from the compiled modules of nvmath-python 1.1, cuda-bindings 12.9 and cuda-core 1.3.
STANDARD = (
    "__future__",
    "_ctypes",
    "collections",
    "collections.abc",
    "ctypes",
    "ctypes.wintypes",
    "dataclasses",
    "enum",
    "functools",
    "glob",
    "importlib.metadata",
    "logging",
    "math",
    "multiprocessing",
    "operator",
    "os",
    "platform",
    "re",
    "rlcompleter",
    "site",
    "struct",
    "sys",
    "tempfile",
    "threading",
    "typing",
    "uuid",
    "warnings",
    "weakref",
)


def core():
    """The modules of cuda.core, by the files of the build for the installed CUDA bindings.

    A wheel of cuda-core holds one build for each major version of CUDA, in cuda/core/cu12 and
    cuda/core/cu13. As it is imported, cuda.core makes the folder of one of them its own, so
    that cuda/core/cu12/_device is imported as cuda.core._device. PyInstaller looks for modules
    where their names say, and would find none of these. Collected under the names of their
    files they are where the packaged application looks, which follows the path of the package.
    """
    major = version("cuda-bindings").split(".")[0]
    folder = Path(distribution("cuda-core").locate_file("cuda/core"))
    names = []
    for path in sorted(folder.rglob("*")):
        parts = path.relative_to(folder).parts
        other = parts[0].startswith("cu") and parts[0][2:].isdigit() and parts[0] != f"cu{major}"
        if other or "__pycache__" in parts:
            continue
        if path.suffix == ".py":
            stem = path.stem
        elif path.name.endswith(tuple(EXTENSION_SUFFIXES)):
            stem = path.name.split(".")[0]
        else:
            continue
        names.append(".".join(("cuda", "core", *parts[:-1], *(() if stem == "__init__" else (stem,)))))
    return names


def carried():
    """The libraries that the wheels for Windows carry, each in the folder that its package adds.

    cuda-bindings and cuda-core both carry the C++ runtime as a file of one name, and each adds
    only its own folder to the search as it is imported. PyInstaller follows what the compiled
    modules import and collects the first copy that it finds. A process that imports
    cuda.bindings before cuda.core, as nvmath-python does, then finds no copy at all.
    """
    found = []
    for name, folder in CARRIED.items():
        place = Path(distribution(name).locate_file(folder))
        found += [(str(path), folder) for path in sorted(place.glob("*.dll"))]
    return found


hiddenimports = [
    name
    for package in ("nvmath", "cuda.bindings", "cuda.pathfinder")
    for name in collect_submodules(package)
]
hiddenimports += core()
hiddenimports += STANDARD
datas = [item for name in DISTRIBUTIONS for item in copy_metadata(name)]
binaries = carried()
