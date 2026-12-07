from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# src/ -> tools/ -> build/ -> CS-654-Project/ (the Deneva repo)
_SRC_DIR = Path(__file__).resolve().parent
REPO_ROOT = _SRC_DIR.parents[2]
BUILD_ROOT = REPO_ROOT / "build"


# Paths: every filesystem location the drivers use. Override fields for other environments (e.g. AWS).
@dataclass
class Paths:
    repo: Path = REPO_ROOT                                # Deneva source (never modified in place)
    work: Path = Path.home() / "deneva-build"             # deps, private source copies, built binaries (fast ext4)
    data: Path = REPO_ROOT.parent / "deneva-docker"       # image/, bin/ (cluster copy) and results/
    resultsDir: Optional[Path] = None                     # results somewhere else than <data>/results (AWS)

    @property
    def deps(self) -> Path:
        return self.work / "deps"

    @property
    def prefix(self) -> Path:
        return self.work / "prefix"

    @property
    def buildBin(self) -> Path:
        return self.work / "bin"

    @property
    def clusterBin(self) -> Path:
        return self.data / "bin"

    @property
    def results(self) -> Path:
        return self.resultsDir or self.data / "results"

    @property
    def imageDir(self) -> Path:
        return self.data / "image"

    def srcCopy(self, alg: str) -> Path:
        return self.work / f"src-{alg}"
