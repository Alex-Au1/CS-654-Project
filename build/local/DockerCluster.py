import hashlib
import shutil
import subprocess
import time
from pathlib import Path
from typing import List

from tools.src.Cluster import Cluster, Node
from tools.src.DenevaBuild import IMAGE_DEBS
from tools.src.Settings import Paths
from tools.src.Shell import ShellTools

DOCKER_EXE = Path("/mnt/c/Program Files/Docker/Docker/resources/bin/docker.exe")
DOCKER_DESKTOP_EXE = Path("/mnt/c/Program Files/Docker/Docker/Docker Desktop.exe")
IMAGE = "deneva-node:1"
BASE_IMAGE = "ubuntu:16.04"
# Official Ubuntu 16.04 base rootfs, docker-imported because Docker Hub is unreachable from Docker Desktop's VM here
UBUNTU_ROOTFS_URL = ("https://cdimage.ubuntu.com/ubuntu-base/releases/16.04/release/"
                     "ubuntu-base-16.04.6-base-amd64.tar.gz")
UBUNTU_ROOTFS_SHA256 = "9c160b522568c0c3f2c396cfe7c966f1a63aa1a5e9f6f966a74fdf3571ad49a0"

NETWORK = "deneva-net"
SUBNET = "172.28.0.0/24"
# 2 physical cores per node, one hyperthread each (Xeon w5-3423: logical CPUs 2k and 2k+1 are siblings)
LOCAL_NODES: List[Node] = [
    Node("deneva-s0", "172.28.0.10", 0, "0,2"),
    Node("deneva-s1", "172.28.0.11", 1, "4,6"),
    Node("deneva-c0", "172.28.0.12", 2, "8,10"),
    Node("deneva-c1", "172.28.0.13", 3, "12,14"),
]
SERVER_MEM = "6g"
CLIENT_MEM = "2g"


# DockerCli: Docker from WSL. Uses native `docker` if Docker Desktop's WSL integration is on, else the Windows
# CLI through interop (then bind-mount paths must be Windows paths).
class DockerCli:
    def __init__(self):
        native = shutil.which("docker")
        useNative = native is not None and ShellTools.run([native, "version"], check=False).returncode == 0
        self.exe = native if useNative else str(DOCKER_EXE)
        self.windowsPaths = not useNative

    def __call__(self, *args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
        return ShellTools.run([self.exe, *args], check=check, capture=capture)

    def ok(self, *args: str) -> bool:
        return self(*args, check=False).returncode == 0

    def hostPath(self, p: Path) -> str:
        if not self.windowsPaths:
            return str(p)
        return ShellTools.run(["wslpath", "-w", str(p)]).stdout.strip()

    def engineReady(self) -> bool:
        r = self("info", "--format", "{{.ServerVersion}}", check=False)
        return r.returncode == 0 and r.stdout.strip()[:1].isdigit()


# DockerDesktop: start Docker Desktop and build the node image, working around this machine's quirks
class DockerDesktop:
    def __init__(self, docker: DockerCli, paths: Paths):
        self.docker = docker
        self.paths = paths

    # start: remove stale AF_UNIX socket files first. Windows cannot delete them, and they make Docker Desktop
    # crash with "listening on unix://...: The file cannot be accessed by the system".
    def start(self, timeoutS: int = 150):
        if self.docker.engineReady():
            ShellTools.log("docker engine already running")
            return
        tasks = ShellTools.run(["tasklist.exe"], check=False).stdout or ""
        if "Docker Desktop.exe" not in tasks:
            localAppData = self._localAppData()
            for stale in [*(localAppData / "Docker" / "run").glob("*"),
                          localAppData / "docker-secrets-engine" / "engine.sock"]:
                try:
                    stale.unlink()
                    ShellTools.log(f"removed stale socket {stale}")
                except (FileNotFoundError, IsADirectoryError):
                    pass
            subprocess.Popen([str(DOCKER_DESKTOP_EXE)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        deadline = time.time() + timeoutS
        while time.time() < deadline:
            if self.docker.engineReady():
                ShellTools.log("docker engine ready")
                return
            time.sleep(5)
        raise RuntimeError("docker engine not ready; check %LOCALAPPDATA%\\Docker\\log\\host\\com.docker.backend.exe.log")

    @staticmethod
    def _localAppData() -> Path:
        win = ShellTools.run(["cmd.exe", "/c", "echo %LOCALAPPDATA%"], cwd=Path("/mnt/c")).stdout.strip()
        return Path(ShellTools.run(["wslpath", "-u", win]).stdout.strip())

    # buildImage: fully offline image build (Docker Desktop's VM has no outbound TCP here)
    def buildImage(self, nodes: List[Node]):
        if not self.docker.ok("image", "inspect", BASE_IMAGE):
            tarball = self.paths.deps / Path(UBUNTU_ROOTFS_URL).name
            ShellTools.download(UBUNTU_ROOTFS_URL, tarball)
            digest = hashlib.sha256(tarball.read_bytes()).hexdigest()
            if digest != UBUNTU_ROOTFS_SHA256:
                raise RuntimeError(f"sha256 mismatch for {tarball}: {digest}")
            self.docker("import", self.docker.hostPath(tarball), BASE_IMAGE)
            ShellTools.log(f"imported {BASE_IMAGE}")
        img = self.paths.imageDir
        (img / "debs").mkdir(parents=True, exist_ok=True)
        for pkg in IMAGE_DEBS:
            for deb in (self.paths.deps / "debs").glob(f"{pkg}_*.deb"):
                shutil.copy2(deb, img / "debs" / deb.name)
        DockerCluster.stageSchemas(self.paths)
        (img / "cfg" / "ifconfig.txt").write_text("".join(f"{n.ip}\n" for n in sorted(nodes, key=lambda n: n.nodeId)))
        if not (img / "Dockerfile").exists():
            raise RuntimeError(f"missing {img / 'Dockerfile'}")
        self.docker("build", "--pull=false", "-t", IMAGE, self.docker.hostPath(img), capture=False)
        ShellTools.log(f"built {IMAGE}")


# DockerCluster: The local docker build of the setup
class DockerCluster(Cluster):
    def __init__(self, docker: DockerCli, paths: Paths, nodes: List[Node] = None, serverCnt: int = 2):
        super().__init__(nodes or LOCAL_NODES, serverCnt, localResults=paths.results,
                         remoteResults="/deneva/results", remoteBin="/deneva/bin", remoteWorkDir="/deneva/run")
        self.docker = docker
        self.paths = paths

    def requireEngine(self):
        if not self.docker.engineReady():
            raise RuntimeError("Docker engine not reachable: start it with  -q docker-start")

    def syncBinaries(self):
        if self.paths.buildBin.is_dir():
            shutil.copytree(self.paths.buildBin, self.paths.clusterBin, dirs_exist_ok=True)

    def up(self):
        self.requireEngine()
        self.paths.clusterBin.mkdir(parents=True, exist_ok=True)
        self.paths.results.mkdir(parents=True, exist_ok=True)
        self.syncBinaries()

        if not self.docker.ok("network", "inspect", NETWORK):
            self.docker("network", "create", "--subnet", SUBNET, NETWORK)
        schemas = DockerCluster.stageSchemas(self.paths)

        for n in self.nodes:
            self.docker("rm", "-f", n.name, check=False)
            mem = SERVER_MEM if n.isServer(self.serverCnt) else CLIENT_MEM
            self.docker("run", "-d", "--name", n.name, "--hostname", n.name, "--network", NETWORK, "--ip", n.ip,
                        "--cpuset-cpus", n.cpus, "--memory", mem, "--cap-add", "NET_ADMIN",
                        "-v", f"{self.docker.hostPath(self.paths.clusterBin)}:{self.remoteBin}:ro",
                        "-v", f"{self.docker.hostPath(self.paths.results)}:{self.remoteResults}",
                        IMAGE)
            # SCHEMA_PATH=/deneva/cfg/ is baked into the image, which older builds gave only YCSB_schema.txt:
            # copy every workload's schema in, so TPCC and PPS builds run without rebuilding the image.
            for schema in schemas:
                self.docker("cp", self.docker.hostPath(schema), f"{n.name}:/deneva/cfg/{schema.name}")

            ShellTools.log(f"up: {n.name} ip={n.ip} node={n.nodeId} cpus={n.cpus} mem={mem}")

    # stageSchemas: copy the checkout's benchmarks/*_schema.txt (YCSB, TPCC_full/short, PPS) into <image>/cfg with
    # Carriage Returns stripped (a CRLF checkout breaks Deneva's schema parser); returns the staged files.
    @staticmethod
    def stageSchemas(paths: Paths) -> List[Path]:
        cfg = paths.imageDir / "cfg"
        cfg.mkdir(parents=True, exist_ok=True)
        out = []
        for src in sorted((paths.repo / "benchmarks").glob("*_schema.txt")):
            dst = cfg / src.name
            dst.write_bytes(src.read_bytes().replace(b"\r", b""))
            out.append(dst)
        return out

    def down(self):
        self.requireEngine()
        for n in self.nodes:
            if self.docker.ok("rm", "-f", n.name):
                ShellTools.log(f"removed {n.name}")
        if self.docker.ok("network", "rm", NETWORK):
            ShellTools.log(f"removed network {NETWORK}")

    def status(self) -> str:
        self.requireEngine()
        return self.docker("ps", "-a", "--filter", "name=deneva-", "--format", "{{.Names}}\t{{.Status}}").stdout

    def startOnNode(self, node: Node, shellCmd: str) -> subprocess.Popen:
        return subprocess.Popen([self.docker.exe, "exec", node.name, "bash", "-c", shellCmd],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
