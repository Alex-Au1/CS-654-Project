import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import List, Optional, Sequence, Union

Cmd = Union[str, Sequence[str]]


# ShellTools: logging, subprocess and download helpers shared by every driver
class ShellTools:
    @staticmethod
    def log(msg: str):
        print(msg, flush=True)

    # run: run a command, raising with its output tail on failure (unless check=False)
    @staticmethod
    def run(cmd: Cmd, cwd: Optional[Path] = None, check: bool = True, capture: bool = True,
            logFile: Optional[Path] = None, timeout: Optional[float] = None) -> subprocess.CompletedProcess:
        shell = isinstance(cmd, str)
        if logFile is not None:
            with open(logFile, "w") as f:
                proc = subprocess.run(cmd, cwd=cwd, shell=shell, stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
        else:
            proc = subprocess.run(cmd, cwd=cwd, shell=shell, timeout=timeout,
                                  stdout=subprocess.PIPE if capture else None,
                                  stderr=subprocess.STDOUT if capture else None, text=True)
        if check and proc.returncode != 0:
            tail = ""
            if logFile is not None:
                tail = "\n".join(Path(logFile).read_text(errors="replace").splitlines()[-20:])
            elif capture and proc.stdout:
                tail = "\n".join(proc.stdout.splitlines()[-20:])
            raise RuntimeError(f"command failed ({proc.returncode}): {cmd}\n{tail}")
        return proc

    # download: fetch a URL to dest unless it already exists (non-empty)
    @staticmethod
    def download(url: str, dest: Path):
        if dest.exists() and dest.stat().st_size > 0:
            ShellTools.log(f"ok   {dest.name} (cached)")
            return
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        req = urllib.request.Request(url, headers={"User-Agent": "deneva-repro"})
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        tmp.rename(dest)
        ShellTools.log(f"ok   {dest.name}")

    @staticmethod
    def die(msg: str):
        print(f"error: {msg}", file=sys.stderr, flush=True)
        sys.exit(1)

    @staticmethod
    def joinArgs(args: List[str]) -> str:
        return " ".join(args)
