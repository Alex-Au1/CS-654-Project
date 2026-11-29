"""EC2 lifecycle for the Deneva cluster, via boto3 (imported lazily so planning/plotting work without it).

Install once in WSL:  ~/deneva-build/venv/bin/pip install boto3
Credentials come from the normal AWS chain (~/.aws/credentials, AWS_PROFILE, env vars); this code never reads or
stores them. Everything it creates is tagged Project=deneva-repro, Cluster=<name>, so discovery is by tag.
"""
import json
import time
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from tools.src.Shell import ShellTools
from ProdConfig import AMI_SSM_PARAM, INSTANCE_TYPES, MAX_SERVERS, PROJECT_TAG, REGION_LOCATIONS, VCPU_QUOTA_CODE

LIVE_STATES = ["pending", "running", "stopping", "stopped", "shutting-down"]


# Host: one EC2 instance in the cluster. role is "server" or "client"; idx is the position within its role.
@dataclass
class Host:
    instanceId: str
    role: str
    idx: int
    publicIp: str
    privateIp: str
    state: str = "running"

    @property
    def name(self) -> str:
        return f"{'s' if self.role == 'server' else 'c'}{self.idx}"


# Inventory: the discovered cluster, cached as JSON so SSH commands do not need boto3 or AWS calls
@dataclass
class Inventory:
    cluster: str
    region: str
    instanceType: str
    ami: str
    keyFile: str
    servers: List[Host] = field(default_factory=list)
    clients: List[Host] = field(default_factory=list)

    @property
    def size(self) -> int:
        return min(len(self.servers), len(self.clients))

    def hosts(self) -> List[Host]:
        return self.servers + self.clients

    def save(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2) + "\n")

    @staticmethod
    def load(path: Path) -> "Inventory":
        if not path.exists():
            raise RuntimeError(f"no inventory at {path}: run `launch` (or `refresh` if the cluster already exists)")
        d = json.loads(path.read_text())
        d["servers"] = [Host(**h) for h in d["servers"]]
        d["clients"] = [Host(**h) for h in d["clients"]]
        return Inventory(**d)


def _boto3():
    try:
        import boto3   # noqa: F401
        return boto3
    except ImportError:
        raise RuntimeError("boto3 is not installed: ~/deneva-build/venv/bin/pip install boto3")


def myPublicCidr() -> str:
    """The caller's public IPv4 as a /32, for the SSH ingress rule (asks AWS's checkip endpoint)."""
    with urllib.request.urlopen("https://checkip.amazonaws.com", timeout=10) as r:
        return r.read().decode().strip() + "/32"


# Ec2Provisioner: creates / discovers / terminates the tagged cluster. Every mutating method is only reached through
# Driver.py commands that require --yes.
class Ec2Provisioner:
    def __init__(self, cluster: str, region: str, profile: Optional[str] = None, session=None):
        self.cluster = cluster
        self.region = region
        self.session = session or _boto3().Session(profile_name=profile, region_name=region)
        self.ec2 = self.session.client("ec2")
        self.pgName = f"{PROJECT_TAG}-{cluster}-pg"
        self.sgName = f"{PROJECT_TAG}-{cluster}-sg"

    def _tags(self, extra: Dict[str, str] = None) -> List[Dict[str, str]]:
        tags = {"Project": PROJECT_TAG, "Cluster": self.cluster, **(extra or {})}
        return [{"Key": k, "Value": v} for k, v in tags.items()]

    @staticmethod
    def _errCode(err) -> str:
        return getattr(err, "response", {}).get("Error", {}).get("Code", "")

    # --- read-only ---------------------------------------------------------------------------------------
    def latestUbuntuAmi(self) -> str:
        return self.session.client("ssm").get_parameter(Name=AMI_SSM_PARAM)["Parameter"]["Value"]

    def vcpuQuota(self) -> Optional[float]:
        try:
            q = self.session.client("service-quotas").get_service_quota(ServiceCode="ec2", QuotaCode=VCPU_QUOTA_CODE)
            return float(q["Quota"]["Value"])
        except Exception as err:   # permission denied etc.: only a warning
            ShellTools.log(f"warning: could not read the vCPU quota ({err.__class__.__name__}); "
                           "check it in the console")
            return None

    def livePrice(self, instanceType: str) -> float:
        """On-demand Linux price per hour from the AWS Pricing API (endpoint lives in us-east-1)."""
        if self.region not in REGION_LOCATIONS:
            raise RuntimeError(f"add {self.region} to REGION_LOCATIONS in ProdConfig.py for --live-price")
        pricing = self.session.client("pricing", region_name="us-east-1")
        filters = {"instanceType": instanceType, "location": REGION_LOCATIONS[self.region],
                   "operatingSystem": "Linux", "tenancy": "Shared", "preInstalledSw": "NA", "capacitystatus": "Used"}
        resp = pricing.get_products(ServiceCode="AmazonEC2", MaxResults=10,
                                    Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in filters.items()])
        for item in resp["PriceList"]:
            product = json.loads(item) if isinstance(item, str) else item
            for term in product.get("terms", {}).get("OnDemand", {}).values():
                for dim in term["priceDimensions"].values():
                    usd = float(dim["pricePerUnit"].get("USD", 0))
                    if usd > 0:
                        return usd
        raise RuntimeError(f"no on-demand price found for {instanceType} in {self.region}")

    def describe(self) -> List[dict]:
        out = []
        pager = self.ec2.get_paginator("describe_instances")
        filters = [{"Name": "tag:Project", "Values": [PROJECT_TAG]}, {"Name": "tag:Cluster", "Values": [self.cluster]},
                   {"Name": "instance-state-name", "Values": LIVE_STATES}]
        for page in pager.paginate(Filters=filters):
            for res in page["Reservations"]:
                out.extend(res["Instances"])
        return out

    def discover(self, keyFile: str) -> Inventory:
        insts = self.describe()
        if not insts:
            raise RuntimeError(f"no live instances tagged Cluster={self.cluster} in {self.region}")
        servers, clients = [], []
        for i in insts:
            tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
            h = Host(i["InstanceId"], tags.get("Role", "?"), int(tags.get("NodeIdx", -1)),
                     i.get("PublicIpAddress", ""), i.get("PrivateIpAddress", ""), i["State"]["Name"])
            (servers if h.role == "server" else clients).append(h)
        servers.sort(key=lambda h: h.idx)
        clients.sort(key=lambda h: h.idx)
        return Inventory(self.cluster, self.region, insts[0]["InstanceType"], insts[0]["ImageId"], keyFile,
                         servers, clients)

    def pickAz(self, instanceType: str, az: Optional[str]) -> str:
        offers = self.ec2.describe_instance_type_offerings(
            LocationType="availability-zone", Filters=[{"Name": "instance-type", "Values": [instanceType]}])
        zones = sorted(o["Location"] for o in offers["InstanceTypeOfferings"])
        if not zones:
            raise RuntimeError(f"{instanceType} is not offered in {self.region}")
        if az and az not in zones:
            raise RuntimeError(f"{instanceType} is not offered in {az}; offered in {' '.join(zones)}")
        return az or zones[0]

    # --- mutating (Driver.py gates these behind --yes) -----------------------------------------------------
    def ensureKeyPair(self, keyName: str, pubKeyFile: Path):
        try:
            self.ec2.describe_key_pairs(KeyNames=[keyName])
            ShellTools.log(f"key pair {keyName} already exists in {self.region}")
        except Exception as err:
            if self._errCode(err) != "InvalidKeyPair.NotFound":
                raise
            self.ec2.import_key_pair(KeyName=keyName, PublicKeyMaterial=pubKeyFile.read_bytes(),
                                     TagSpecifications=[{"ResourceType": "key-pair", "Tags": self._tags()}])
            ShellTools.log(f"imported {pubKeyFile} as key pair {keyName}")

    def _defaultSubnet(self, az: str):
        vpcs = self.ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
        if not vpcs:
            raise RuntimeError(f"no default VPC in {self.region}; pass --subnet (a public subnet in {az})")
        vpc = vpcs[0]["VpcId"]
        subnets = self.ec2.describe_subnets(Filters=[{"Name": "vpc-id", "Values": [vpc]},
                                                     {"Name": "availability-zone", "Values": [az]},
                                                     {"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
        if not subnets:
            raise RuntimeError(f"no default subnet in {az}; pass --subnet")
        return vpc, subnets[0]["SubnetId"]

    def _vpcOfSubnet(self, subnet: str) -> str:
        return self.ec2.describe_subnets(SubnetIds=[subnet])["Subnets"][0]["VpcId"]

    def ensurePlacementGroup(self) -> str:
        try:
            self.ec2.describe_placement_groups(GroupNames=[self.pgName])
        except Exception as err:
            if self._errCode(err) not in ("InvalidPlacementGroup.Unknown", "InvalidGroup.NotFound"):
                raise
            self.ec2.create_placement_group(GroupName=self.pgName, Strategy="cluster",
                                            TagSpecifications=[{"ResourceType": "placement-group",
                                                                "Tags": self._tags()}])
            ShellTools.log(f"created cluster placement group {self.pgName}")
        return self.pgName

    def ensureSecurityGroup(self, vpc: str, sshCidr: str) -> str:
        found = self.ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [self.sgName]},
                                                           {"Name": "vpc-id", "Values": [vpc]}])["SecurityGroups"]
        if found:
            sg = found[0]["GroupId"]
        else:
            sg = self.ec2.create_security_group(
                GroupName=self.sgName, VpcId=vpc, Description="Deneva repro: SSH from the driver, all traffic in-group",
                TagSpecifications=[{"ResourceType": "security-group", "Tags": self._tags()}])["GroupId"]
            ShellTools.log(f"created security group {sg} ({self.sgName})")
        rules = [
            {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": sshCidr, "Description": "driver"}]},
            {"IpProtocol": "-1", "UserIdGroupPairs": [{"GroupId": sg, "Description": "cluster-internal"}]},
        ]
        for rule in rules:
            try:
                self.ec2.authorize_security_group_ingress(GroupId=sg, IpPermissions=[rule])
            except Exception as err:
                if self._errCode(err) != "InvalidPermission.Duplicate":
                    raise
        return sg

    @staticmethod
    def userData(maxHours: float) -> str:
        """Boot script: a hard shutdown timer (shutdown = terminate, see InstanceInitiatedShutdownBehavior) so a
        forgotten cluster stops billing, Amazon Time Sync for chrony, and the work dir."""
        minutes = max(1, int(maxHours * 60))
        return "\n".join([
            "#!/bin/bash",
            f"shutdown -h +{minutes} 'deneva-repro safety timer'",
            "mkdir -p /etc/chrony/sources.d",
            "echo 'server 169.254.169.123 prefer iburst minpoll 4 maxpoll 4' > /etc/chrony/sources.d/aws-timesync.sources",
            "chronyc reload sources || systemctl restart chrony || true",
            "mkdir -p /home/ubuntu/deneva && chown ubuntu:ubuntu /home/ubuntu/deneva",
            "",
        ])

    def launch(self, instanceType: str, size: int, keyName: str, keyFile: str, sshCidr: str, ami: Optional[str],
               az: Optional[str], subnet: Optional[str], maxHours: float, rootGb: int = 16) -> Inventory:
        if not 1 <= size <= MAX_SERVERS:
            raise RuntimeError(f"size must be 1..{MAX_SERVERS}")
        if instanceType not in INSTANCE_TYPES:
            raise RuntimeError(f"unknown instance type {instanceType}")
        if self.describe():
            raise RuntimeError(f"cluster {self.cluster} already has live instances: `refresh` to use them, "
                               "or `terminate --yes` first")
        az = self.pickAz(instanceType, az)
        if subnet:
            vpc = self._vpcOfSubnet(subnet)
        else:
            vpc, subnet = self._defaultSubnet(az)
        ami = ami or self.latestUbuntuAmi()
        pg = self.ensurePlacementGroup()
        sg = self.ensureSecurityGroup(vpc, sshCidr)
        count = 2 * size
        ShellTools.log(f"launching {count} x {instanceType} in {az} "
                       f"(AMI {ami}, placement group {pg}, max {maxHours} h)")
        # One request for all instances: AWS recommends this for cluster placement groups (fewer capacity errors).
        resp = self.ec2.run_instances(
            ImageId=ami, InstanceType=instanceType, KeyName=keyName, MinCount=count, MaxCount=count,
            Placement={"GroupName": pg, "AvailabilityZone": az},
            NetworkInterfaces=[{"DeviceIndex": 0, "SubnetId": subnet, "Groups": [sg],
                                "AssociatePublicIpAddress": True, "DeleteOnTermination": True}],
            BlockDeviceMappings=[{"DeviceName": "/dev/sda1",
                                  "Ebs": {"VolumeSize": rootGb, "VolumeType": "gp3", "DeleteOnTermination": True}}],
            InstanceInitiatedShutdownBehavior="terminate",
            MetadataOptions={"HttpTokens": "required"},
            UserData=self.userData(maxHours),
            TagSpecifications=[{"ResourceType": "instance", "Tags": self._tags({"Role": "pending"})},
                               {"ResourceType": "volume", "Tags": self._tags()}])
        ids = sorted(i["InstanceId"] for i in resp["Instances"])
        for k, iid in enumerate(ids):
            role, idx = ("server", k) if k < size else ("client", k - size)
            self.ec2.create_tags(Resources=[iid], Tags=self._tags(
                {"Role": role, "NodeIdx": str(idx), "Name": f"{self.cluster}-{role[0]}{idx}"}))
        ShellTools.log("waiting for instances to be running ...")
        self.ec2.get_waiter("instance_running").wait(InstanceIds=ids, WaiterConfig={"Delay": 5, "MaxAttempts": 120})
        inv = self.discover(keyFile)
        if len(inv.servers) != size or len(inv.clients) != size or any(not h.publicIp for h in inv.hosts()):
            raise RuntimeError("launch finished but the inventory is incomplete; run `refresh` and `status`")
        return inv

    def terminate(self, keepNetwork: bool = False) -> List[str]:
        ids = [i["InstanceId"] for i in self.describe()]
        if ids:
            ShellTools.log(f"terminating {len(ids)} instances: {' '.join(ids)}")
            self.ec2.terminate_instances(InstanceIds=ids)
            self.ec2.get_waiter("instance_terminated").wait(InstanceIds=ids,
                                                             WaiterConfig={"Delay": 10, "MaxAttempts": 90})
        else:
            ShellTools.log("no live instances")
        if not keepNetwork:
            self._deleteNetwork()
        return ids

    def _deleteNetwork(self):
        for g in self.ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [self.sgName]}])[
                "SecurityGroups"]:
            for attempt in range(12):   # ENIs of terminated instances can linger for a moment
                try:
                    self.ec2.delete_security_group(GroupId=g["GroupId"])
                    ShellTools.log(f"deleted security group {g['GroupId']}")
                    break
                except Exception as err:
                    if self._errCode(err) != "DependencyViolation" or attempt == 11:
                        raise
                    time.sleep(10)
        try:
            self.ec2.delete_placement_group(GroupName=self.pgName)
            ShellTools.log(f"deleted placement group {self.pgName}")
        except Exception as err:
            if self._errCode(err) not in ("InvalidPlacementGroup.Unknown", "InvalidGroup.NotFound"):
                raise
