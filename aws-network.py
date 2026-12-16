#!/usr/bin/env python3
"""Read-only AWS network inventory. Python 3.8+ and AWS CLI v2. No output files."""
import argparse
import datetime
import ipaddress as ip
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import zip_longest


def cell(value):
    if value is None or value == "":
        return "-"
    if isinstance(value, (list, dict, bool)):
        value = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return "".join(c if c.isprintable() else " " for c in str(value))


def paint(text, style):
    return f"\033[{style}m{text}\033[0m" if color and style else text


def line(text, style="", *, label=""):
    text = label + cell(text)
    def render(part):
        nonlocal label
        if label:
            prefix = paint(label, "1;35")
            part = part[len(label):]
            label = ""
            return prefix + part
        return paint(part, style)
    while len(text) > width:
        cut = text.rfind(" ", width // 2, width) + 1 or width
        print(render(text[:cut]))
        text = "    " + text[cut:]
    print(render(text), flush=True)


def section(title):
    print()
    line(title, "1;34")


def tint(key, value):
    if value in ("IN*", "OUT*", "0.0.0.0/0", "::/0", "internet-facing", "public"):
        return "1;33"
    if key == "Public" and value not in ("-", "false"):
        return "1;33"
    if value in ("healthy", "active", "available", "running"):
        return 32
    if value in ("unhealthy", "blackhole", "failed"):
        return "1;31"
    return {"deny": 35, "-": 90}.get(value)


def split_cell(value, size):
    parts = []
    while len(value) > size:
        cut = value.rfind(" ", size // 2, size) + 1 or size
        parts.append(value[:cut])
        value = value[cut:]
    return parts + [value]


def table(header, items):
    keys = header.split("|")
    rows = [list(map(cell, row)) for row in items]
    if not rows:
        line("  " + keys[0] + "  |  No rows returned", 90)
        return
    sizes = [max(map(len, col)) for col in zip(keys, *rows)]
    while sum(sizes) + 2 * len(keys) > width:
        candidates = [i for i, size in enumerate(sizes) if size > len(keys[i])]
        if not candidates:
            break
        sizes[max(candidates, key=sizes.__getitem__)] -= 1
    for row in [keys] + rows:
        parts = [split_cell(v, w)
                 for v, w in zip(row, sizes)]
        for chunk in zip_longest(*parts, fillvalue=""):
            print("".join("  " + paint(v.ljust(w), "1;36" if row is keys else tint(k, x))
                          for k, x, v, w in zip(keys, row, chunk, sizes)))
        if row is keys:
            print(paint("".join("  " + "-" * w for w in sizes), 90))


class RegionalCatalog:
    """Discover optional service footprints once per run using AWS public parameters."""
    # CLI names to SSM service codes. Global services and core VPC APIs run directly.
    codes = {
        "apprunner": "apprunner", "network-firewall": "network-firewall",
        "redshift-serverless": "redshift-serverless", "redshift": "redshift",
        "transfer": "transfer", "opensearch": "es", "eks": "eks", "ecs": "ecs",
        "lambda": "lambda", "apigateway": "apigateway", "apigatewayv2": "apigateway",
    }

    def __init__(self, client):
        self.client = client
        self.regions = {}

    def supports(self, service, region):
        code = self.codes.get(service)
        if not code:
            return True
        if code not in self.regions:
            path = f"/aws/service/global-infrastructure/services/{code}/regions"
            result = self.client.call("ssm", "get-parameters-by-path", "--path", path)
            params = result.get("Parameters") if result else None
            # Empty, partial or malformed results cannot establish non-availability.
            if isinstance(params, list) and params and all(
                isinstance(p, dict) and isinstance(p.get("Value"), str)
                and re.fullmatch(r"[a-z]{2}-[a-z0-9-]+-[0-9]+", p["Value"])
                and p.get("Name") == path + "/" + p["Value"] for p in params
            ):
                self.regions[code] = {p["Value"] for p in params}
            else:
                self.regions[code] = None
                if result is not None:
                    line(f"  INFO - No usable SSM region list for {code}. Checking directly.", 90)
        supported = self.regions[code]
        return supported is None or region in supported


class AWS:
    """One region. Let the CLI handle credentials, retries and standard pagination."""
    def __init__(self, region, profile, catalog=None):
        self.catalog = catalog
        self.skipped = set()
        self.region = region
        self.profile = profile
        self.cache = {}
        self.options = ["--region", region, "--output", "json"]
        if profile:
            self.options.extend(["--profile", profile])
        self.issues = set()
        self._prefixes = {}

    def warn(self, reason):
        if reason not in self.issues:
            line("  ! INCOMPLETE - " + reason, "1;31")
            self.issues.add(reason)

    def read_error(self, service, reason):
        if service == "ssm":
            line(f"  INFO - {reason}. Checking service directly.", 90)
        else:
            self.warn(reason)

    def call(self, service, action, *args, absent=()):
        key = (service, action, *args)
        if key in self.cache:
            return self.cache[key]
        try:
            raw = subprocess.check_output(["aws", *key, *self.options], stderr=subprocess.PIPE)
            # AWS CLI can render a successful empty WAF result as no stdout.
            # Only normalize this operation after a zero exit status.
            if (service, action) == ("wafv2", "get-web-acl-for-resource") and raw.strip() in (b"", b"null"):
                result = {}
            else:
                result = json.loads(raw)
            if (not isinstance(result, dict) or result.get("NextToken") or result.get("NextContinuationToken")
                    or (result.get("NextMarker") and action != "list-web-acls")
                    or result.get("IsTruncated") or result.get("position")):
                raise ValueError()
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode(errors="replace").strip()
            if any("(" + code + ")" in detail for code in absent):
                return {}
            self.read_error(service, f"{self.region} {service} {action} {join(args[:2])} - {detail[:300] or 'CLI failed'}")
            return None
        except json.JSONDecodeError:
            self.read_error(service, f"{self.region} {service} {action} {join(args[:2])} - AWS CLI succeeded but returned empty or invalid JSON")
            return None
        except ValueError:
            self.read_error(service, f"Missing or incomplete {service} {action} {join(args[:2])}")
            return None
        if action in ("describe-vpcs", "describe-target-health", "describe-rules", "describe-transit-gateway-attachments",
                      "describe-addresses", "get-web-acl-for-resource", "describe-nat-gateways"):
            self.cache[key] = result
        return result

    def read(self, service, action, field, *args, kind=list):
        if self.catalog and not self.catalog.supports(service, self.region):
            if service not in self.skipped:
                label = "App Runner" if service == "apprunner" else service
                line(f"  SKIPPED - {label} is not listed by AWS in {self.region}.", 90)
                self.skipped.add(service)
            return kind()
        data = self.call(service, action, *args)
        if data is not None:
            if isinstance(data.get(field), kind):
                return data[field]
            self.warn(f"Missing {field} in {action} " + " ".join(args))
        return kind()

    def prefix_entries(self, pl):
        if pl not in self._prefixes:
            self._prefixes[pl] = self.read("ec2", "get-managed-prefix-list-entries", "Entries", "--prefix-list-id", pl)
        return self._prefixes[pl]

    def ec2(self, action, key):
        return self.read("ec2", "describe-" + action, key)


def join(items):
    return ", ".join(str(x) for x in items if x is not None)


def values(items, key):
    return join(i.get(key) for i in items)


def name(instance):
    return next((t["Value"] for t in instance.get("Tags", []) if t["Key"] == "Name"), "-")


def first(obj, *fields):
    return next((obj[k] for k in fields if obj.get(k)), None)


def waf(aws, scope):
    section("WAF " + scope)
    marker = []
    seen = set()
    while True:
        page = aws.call("wafv2", "list-web-acls", "--scope", scope, *marker)
        if page is None:
            return
        for item in page["WebACLs"]:
            acl = aws.read("wafv2", "get-web-acl", "WebACL", "--scope", scope,
                           "--name", item["Name"], "--id", item["Id"], kind=dict)
            if acl and scope == "REGIONAL" and item.get("ARN"):
                attached = []
                for resource_type in ("APPLICATION_LOAD_BALANCER", "API_GATEWAY", "APPSYNC", "COGNITO_USER_POOL",
                                      "APP_RUNNER_SERVICE", "VERIFIED_ACCESS_INSTANCE"):
                    for arn in aws.read("wafv2", "list-resources-for-web-acl", "ResourceArns",
                                        "--web-acl-arn", item["ARN"], "--resource-type", resource_type):
                        attached.append((item["Name"], resource_type, arn))
                report("WAF ASSOCIATIONS", "Web ACL|Type|Resource", attached)
            if acl:
                line(f"  {acl['Name']}   Default: {cell(acl.get('DefaultAction'))}", 1)
                table("Order|Name|Action|Statement",
                      ((r["Priority"], r["Name"], first(r, "Action", "OverrideAction"), r.get("Statement"))
                       for r in sorted(acl.get("Rules", []), key=lambda r: r["Priority"])))
        nxt = page.get("NextMarker")
        if not nxt:
            return
        if nxt in seen:
            aws.warn("Repeated WAF pagination marker")
            return
        seen.add(nxt)
        marker = ["--next-marker", nxt]


def firewalls(aws):
    section("AWS NETWORK FIREWALL")
    def fetch(action, field, flag, arn):
        return aws.read("network-firewall", "describe-" + action, field, "--" + flag + "-arn", arn, kind=dict)
    for item in aws.read("network-firewall", "list-firewalls", "Firewalls"):
        fw = fetch("firewall", "Firewall", "firewall", item["FirewallArn"])
        if not fw:
            continue
        arn = fw["FirewallPolicyArn"]
        table("Firewall|VPC|Policy", [(fw.get("FirewallName"), fw.get("VpcId"), arn)])
        policy = fetch("firewall-policy", "FirewallPolicy", "firewall-policy", arn)
        table("Policy field|Value", policy.items())
        for ref in policy.get("StatelessRuleGroupReferences", []) + policy.get("StatefulRuleGroupReferences", []):
            line("  " + ref["ResourceArn"], 1)
            table("Rule group field|Value", fetch("rule-group", "RuleGroup", "rule-group", ref["ResourceArn"]).items())
    waf(aws, "REGIONAL")


def actions(items):
    return join(a["Type"] + (" " + cell(target) if target else "")
                for a in items for target in [first(a, "ForwardConfig", "TargetGroupArn")])


def show_lb(aws, lb, listeners, subs):
    groups = join(lb.get("SecurityGroups", []))
    if "LoadBalancerArn" not in lb:
        table("Classic LB|Scheme|Groups|Instances",
              [(lb["LoadBalancerName"], lb["Scheme"], groups, values(lb.get("Instances", []), "InstanceId"))])
        table("Protocol|Port|Backend|Port", ((l["Protocol"], l["LoadBalancerPort"], l["InstanceProtocol"],
                                              l["InstancePort"]) for l in listeners))
        return
    arn = lb["LoadBalancerArn"]
    table("Load balancer|Type|Scheme|VPC|Groups|Subnets",
          [(lb["LoadBalancerName"], lb.get("Type"), lb.get("Scheme"), lb.get("VpcId"), groups, join(subs))])
    table("Protocol|Port|Listener|Default action",
          ((l["Protocol"], l.get("Port"), l["ListenerArn"].split("/")[-1], actions(l.get("DefaultActions", [])))
           for l in listeners))
    if "/app/" in arn:
        for l in listeners:
            listener = l["ListenerArn"]
            rules = aws.read("elbv2", "describe-rules", "Rules", "--listener-arn", listener)
            table("Listener|Order|Conditions|Actions",
                  ((listener.split("/")[-1], r["Priority"], r.get("Conditions"), actions(r["Actions"]))
                   for r in rules if not r.get("IsDefault")))
    for target in aws.read("elbv2", "describe-target-groups", "TargetGroups", "--load-balancer-arn", arn):
        group = target["TargetGroupArn"]
        line("    " + group)
        health = aws.read("elbv2", "describe-target-health", "TargetHealthDescriptions", "--target-group-arn", group)
        table("Target|Port|Health", ((t["Target"]["Id"], t["Target"].get("Port"), t["TargetHealth"]["State"])
                                     for t in health))


def show_routes(aws, subnets, tables, mains, acls, routes, networks, igws):
    section("SUBNETS AND ROUTES")
    table("Subnet|VPC|Zone|IPv4|IPv6|Route table|ACL",
          ((sid, s["VpcId"], s.get("AvailabilityZone"), s.get("CidrBlock"),
            values(s.get("Ipv6CidrBlockAssociationSet", []), "Ipv6CidrBlock"),
            tables.get(sid, mains.get(s["VpcId"], {})).get("RouteTableId"), acls.get(sid, {}).get("NetworkAclId"))
           for sid, s in subnets.items()))
    for rt in routes:
        main = "main" if any(a.get("Main") for a in rt["Associations"]) else ""
        print()
        line(f"  {rt['RouteTableId']}   {rt['VpcId']}   {main}", 1)
        table("Destination|Target|State",
              ((first(r, "DestinationCidrBlock", "DestinationIpv6CidrBlock", "DestinationPrefixListId"),
                first(r, "NatGatewayId", "GatewayId", "TransitGatewayId", "VpcPeeringConnectionId",
                      "EgressOnlyInternetGatewayId", "NetworkInterfaceId", "LocalGatewayId", "CoreNetworkArn",
                      "OdbNetworkArn"), r["State"]) for r in rt["Routes"]))
    section("NETWORK ACLs  |  first match by direction")
    protocols = {"-1": "all", "6": "TCP", "17": "UDP", "1": "ICMP", "58": "ICMPv6"}
    for acl in networks:
        print()
        line(f"  {acl['NetworkAclId']}   {acl.get('VpcId', '-')}   Subnets: {values(acl['Associations'], 'SubnetId')}", 1)
        rows = []
        for e in sorted(acl["Entries"], key=lambda x: (x["Egress"], x["RuleNumber"])):
            p, icmp = e.get("PortRange"), e.get("IcmpTypeCode")
            port = f"{p['From']}-{p['To']}" if p else f"{icmp['Type']}/{icmp['Code']}" if icmp else "all"
            rows.append(("OUT" if e["Egress"] else "IN", e["RuleNumber"], e["RuleAction"],
                         protocols.get(e["Protocol"], e["Protocol"]), port, first(e, "CidrBlock", "Ipv6CidrBlock")))
        table("Dir|Order|Action|Protocol|Ports or ICMP|Peer", rows)
    section("GATEWAYS AND ELASTIC IPs")
    table("NAT|Type|State|VPC|Subnet/mode|Private|Public",
          ((x["NatGatewayId"], x.get("ConnectivityType"), x.get("State"), x.get("VpcId"),
            first(x, "SubnetId", "AvailabilityMode"), values(x["NatGatewayAddresses"], "PrivateIp"),
            values(x["NatGatewayAddresses"], "PublicIp")) for x in aws.ec2("nat-gateways", "NatGateways")))
    table("Internet gateway|VPC", ((x["InternetGatewayId"], values(x["Attachments"], "VpcId")) for x in igws))
    table("IPv6 egress gateway|VPC", ((x["EgressOnlyInternetGatewayId"], values(x["Attachments"], "VpcId"))
          for x in aws.ec2("egress-only-internet-gateways", "EgressOnlyInternetGateways")))
    table("Elastic IP|Allocation|Interface or association|Private",
          ((x["PublicIp"], x.get("AllocationId"), first(x, "NetworkInterfaceId", "AssociationId") or "unassociated",
            x.get("PrivateIpAddress")) for x in aws.ec2("addresses", "Addresses")))
    section("VPC PEERING AND TRANSIT GATEWAY ATTACHMENTS")
    def peer(p):
        return p["OwnerId"] + "/" + p["VpcId"]
    table("Peering|Status|Requester|Accepter",
          ((x["VpcPeeringConnectionId"], x["Status"]["Code"], peer(x["RequesterVpcInfo"]), peer(x["AccepterVpcInfo"]))
           for x in aws.ec2("vpc-peering-connections", "VpcPeeringConnections")))
    table("Transit gateway|Attachment|Type|Resource|State|Route table",
          ((x["TransitGatewayId"], x["TransitGatewayAttachmentId"], x["ResourceType"], x["ResourceId"], x["State"],
            x.get("Association", {}).get("TransitGatewayRouteTableId"))
           for x in aws.ec2("transit-gateway-attachments", "TransitGatewayAttachments")))


def show_vpcs(aws, subnets, groups):
    section("VPCs")
    vpcs = aws.ec2("vpcs", "Vpcs")
    def counts(resources, action):
        if any(action in issue for issue in aws.issues):
            return defaultdict(lambda: "unknown")
        return Counter(r.get("VpcId") for r in resources)

    subnet_counts = counts(subnets.values(), "describe-subnets")
    group_counts = counts(groups.values(), "describe-security-groups")
    rows = []
    for vpc in sorted(vpcs, key=lambda x: x["VpcId"]):
        vid = vpc["VpcId"]
        ipv4 = [vpc.get("CidrBlock")] + [a.get("CidrBlock") for a in vpc.get("CidrBlockAssociationSet", [])]
        ipv6 = values(vpc.get("Ipv6CidrBlockAssociationSet", []), "Ipv6CidrBlock")
        rows.append((vid, name(vpc), join(dict.fromkeys(ipv4)), ipv6, vpc.get("IsDefault"),
                     subnet_counts[vid], group_counts[vid]))
    table("VPC|Name|IPv4 CIDRs|IPv6 CIDRs|Default|Subnets|Security groups", rows)


def show_resources(aws, rules, instances, interfaces, dbs, clusters, balancers, sg):
    uses = defaultdict(set)
    by_group = defaultdict(list)
    for r in rules:
        by_group[r["GroupId"]].append(r)
    for e in interfaces:
        iid = e.get("Attachment", {}).get("InstanceId")
        label = f"{iid} {name(instances.get(iid, {}))}" if iid else f"{e.get('InterfaceType', '')} {e.get('Description', '')}"
        for g in e.get("Groups", []):
            uses[g["GroupId"]].add(label)
    for _, lb in balancers:
        for gid in lb.get("SecurityGroups", []):
            uses[gid].add("LB " + lb["LoadBalancerName"])
    for db in dbs:
        for g in db.get("VpcSecurityGroups", []):
            uses[g["VpcSecurityGroupId"]].add("RDS " + db["DBInstanceIdentifier"])
    for cluster, cfg in clusters.items():
        for gid in [cfg.get("clusterSecurityGroupId"), *cfg.get("securityGroupIds", [])]:
            uses[gid].add("EKS " + cluster)
    line("SECURITY GROUPS  |  * = literal /0 peer, reachability unverified", "1;34")
    for gid in sorted(sg.keys() | by_group.keys()):
        g = sg.get(gid, {})
        print()
        line(f"  {gid}  {g.get('GroupName', '?')}  {g.get('VpcId', '?')}  {g.get('Description', '')}", "1;36")
        line(" | ".join(sorted(uses[gid])) or "none observed", label="    Attached: ")
        rows = []
        for r in sorted(by_group[gid], key=lambda x: (x["IsEgress"], x["IpProtocol"], x.get("FromPort", -1),
                                                     x.get("SecurityGroupRuleId", ""))):
            peer = first(r, "CidrIpv4", "CidrIpv6", "PrefixListId") or r.get("ReferencedGroupInfo", {}).get("GroupId", "?")
            direction = "OUT" if r["IsEgress"] else "IN"
            if peer in ("0.0.0.0/0", "::/0"):
                direction += "*"
            p, lo, hi = r["IpProtocol"], r.get("FromPort"), r.get("ToPort")
            if p == "-1":
                p = "all"
            elif p in ("icmp", "icmpv6"):
                p += f" type/code {r.get('FromPort', -1)}/{r.get('ToPort', -1)}"
            elif lo is not None:
                p += f"/{lo}" if lo == hi else f"/{lo}-{hi}"
            rows.append((direction, p, peer, sg.get(peer, {}).get("GroupName"), r.get("SecurityGroupRuleId"), r.get("Description")))
        table("Dir|Protocol/port|Peer|Peer group|Rule ID|Description", rows)
    section("EC2")
    table("Instance|Name|State|Subnet|Private|Public|Groups",
          ((iid, name(i), i.get("State", {}).get("Name"), i.get("SubnetId"), i.get("PrivateIpAddress"),
            i.get("PublicIpAddress"), values(i.get("SecurityGroups", []), "GroupId")) for iid, i in instances.items()))
    section("NETWORK INTERFACES")
    table("Interface|Instance/type|Subnet|Private|Public|IPv6|Groups|Description",
          ((e["NetworkInterfaceId"], e.get("Attachment", {}).get("InstanceId") or e.get("InterfaceType"), e.get("SubnetId"),
            values(e.get("PrivateIpAddresses", []), "PrivateIpAddress"),
            join(p.get("Association", {}).get("PublicIp") for p in e.get("PrivateIpAddresses", [])) or e.get("Association", {}).get("PublicIp"),
            values(e.get("Ipv6Addresses", []), "Ipv6Address"), values(e.get("Groups", []), "GroupId"), e.get("Description"))
           for e in interfaces))
    section("RDS")
    table("Database|Public|Port|Groups", ((d["DBInstanceIdentifier"], d.get("PubliclyAccessible"),
          d.get("Endpoint", {}).get("Port"), values(d.get("VpcSecurityGroups", []), "VpcSecurityGroupId")) for d in dbs))
    section("EKS")
    table("Cluster|Public|Private|Public CIDRs|Cluster SG|Extra groups|Subnets",
          ((n, c.get("endpointPublicAccess"), c.get("endpointPrivateAccess"), join(c.get("publicAccessCidrs", [])),
            c.get("clusterSecurityGroupId"), join(c.get("securityGroupIds", [])), join(c.get("subnetIds", [])))
           for n, c in clusters.items()))
    for pl in sorted({r["PrefixListId"] for r in rules if r.get("PrefixListId")}):
        section("PREFIX LIST " + pl)
        table("CIDR|Description", ((x["Cidr"], x.get("Description")) for x in
              aws.prefix_entries(pl)))
    section("LOAD BALANCERS")

# Exclude private, shared, documentation, multicast and reserved address space.
reserved=[ip.ip_network(x) for x in (
 "0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 "
 "192.0.0.0/24 192.0.2.0/24 192.88.99.0/24 192.168.0.0/16 198.18.0.0/15 "
 "198.51.100.0/24 203.0.113.0/24 224.0.0.0/3 2001::/23 2001:db8::/32 2002::/16 3fff::/20").split()]
v6=ip.ip_network("2000::/3")
def public(addr):
    return (addr.version==4 or addr in v6) and not any(addr in n for n in reserved)

# All intervals are half-open. Split at every policy boundary so the same
# remote address must satisfy ingress, return ACL and longest-prefix routing.
def segments(low,high,points):
    cuts=[low]+sorted({x for x in points if low<x<high})+[high]
    return zip(cuts,cuts[1:])

def span(net):
    return int(net.network_address),int(net.broadcast_address)+1

def ports(rule,acl=False):
    if str(rule.get("Protocol" if acl else "IpProtocol"))=="-1": return 1,65536
    r=rule.get("PortRange",{}) if acl else rule
    return max(1,r.get("From" if acl else "FromPort",1)),r.get("To" if acl else "ToPort",65535)+1

def acl_allowed(entries,low,high):
    result=[]
    for a,b in segments(low,high,(x for _,bounds in entries for x in bounds)):
        for action,(l,h) in entries:
            if l<=a<h:
                if action=="allow":
                    if result and result[-1][1]==a: result[-1]=(result[-1][0],b)
                    else: result.append((a,b))
                break
    return result


def report(title, header, rows):
    rows = list(rows)
    if rows:
        section(title)
        table(header, rows)


def effective(network, intervals):
    """Use a shorter exception list when most public addresses pass."""
    ctor = ip.IPv4Address if network.version == 4 else ip.IPv6Address
    def compact(parts):
        merged = []
        for lo, hi in parts:
            if merged and merged[-1][1] == lo:
                merged[-1] = (merged[-1][0], hi)
            else:
                merged.append((lo, hi))
        return join(str(n) for a, b in merged for n in ip.summarize_address_range(ctor(a), ctor(b-1)))
    passed, failed = intervals
    if not failed:
        return str(network)
    included = compact(passed)
    excluded = f"{network} except {compact(failed)}"
    return min(included, excluded, key=len)


def batch(items, size):
    for start in range(0, len(items), size):
        yield items[start:start+size]


def task_names(aws):
    tasks = {}
    for cluster in aws.read("ecs", "list-clusters", "clusterArns"):
        ids = aws.read("ecs", "list-tasks", "taskArns", "--cluster", cluster)
        for part in batch(ids, 100):
            result = aws.call("ecs", "describe-tasks", "--cluster", cluster, "--tasks", *part) or {}
            if result.get("failures"):
                aws.warn("Unresolved ECS tasks in " + cluster)
            for task in result.get("tasks", []):
                for attachment in task.get("attachments", []):
                    details = {p["name"]: p.get("value") for p in attachment.get("details", [])}
                    if details.get("networkInterfaceId"):
                        tasks[details["networkInterfaceId"]] = "ECS " + "/".join((
                            cluster.split("/")[-1], task.get("group", ""), task["taskArn"].split("/")[-1]))
    return tasks


def backend_rows(aws, lb, listener, instances):
    def target_label(t):
        if t in instances:
            return f"EC2 {t} {name(instances[t])}"
        return t
    if "LoadBalancerArn" not in lb:
        for i in lb.get("Instances", []):
            yield "classic", "-", target_label(i["InstanceId"]), listener["InstancePort"], "-"
        if not lb.get("Instances"):
            yield "classic", "-", "No registered instances", listener["InstancePort"], "-"
        return
    routes = [("default", listener.get("DefaultActions", []))]
    if lb.get("Type") == "application":
        for r in aws.read("elbv2", "describe-rules", "Rules", "--listener-arn", listener["ListenerArn"]):
            if not r.get("IsDefault"):
                condition = " ".join(c["Field"] + "=" + join(c.get("Values", [])) for c in r.get("Conditions", []))
                routes.append((str(r["Priority"]) + " " + condition, r["Actions"]))
    for label, acts in routes:
        for act in acts:
            if act["Type"] != "forward":
                yield label, "-", act["Type"], "-", "-"
                continue
            targets = act.get("ForwardConfig", {}).get("TargetGroups") or [act]
            for ref in targets:
                arn = ref["TargetGroupArn"]
                tg = arn.split("/")[-2] if "/" in arn else arn
                if "Weight" in ref:
                    tg += f" (weight {ref['Weight']})"
                health = aws.read("elbv2", "describe-target-health", "TargetHealthDescriptions", "--target-group-arn", arn)
                if not health:
                    yield label, tg, "No targets returned", "-", "-"
                for item in health:
                    target = item["Target"]
                    yield label, tg, target_label(target["Id"]), target.get("Port"), item["TargetHealth"]["State"]


def trust(aws, account, rules, routes, sg):
    findings = []
    vpc_ranges = defaultdict(list)
    for v in aws.ec2("vpcs", "Vpcs"):
        for block in [v.get("CidrBlock")] + [a.get("CidrBlock") for a in v.get("CidrBlockAssociationSet", [])] + [
                a.get("Ipv6CidrBlock") for a in v.get("Ipv6CidrBlockAssociationSet", [])]:
            if block:
                vpc_ranges[v["VpcId"]].append(ip.ip_network(block))
    for r in rules:
        ref = r.get("ReferencedGroupInfo", {})
        peer = first(r, "CidrIpv4", "CidrIpv6", "PrefixListId") or ref.get("GroupId", "")
        reasons = []
        if ref.get("UserId") and ref["UserId"] != account:
            reasons.append("account " + ref["UserId"])
        if ref.get("VpcId") and ref["VpcId"] != sg.get(r["GroupId"], {}).get("VpcId"):
            reasons.append("VPC " + ref["VpcId"])
        if ref.get("VpcPeeringConnectionId"):
            reasons.append("peering " + ref["VpcPeeringConnectionId"])
        if peer in ("0.0.0.0/0", "::/0"):
            reasons.append("any destination" if r["IsEgress"] else "any source")
        if r["IpProtocol"] == "-1":
            reasons.append("all protocols")
        if "/" in peer:
            n = ip.ip_network(peer)
            vpc = sg.get(r["GroupId"], {}).get("VpcId")
            if n.prefixlen and any(net.version == n.version and net.subnet_of(n) for net in vpc_ranges[vpc]):
                reasons.append("covers VPC CIDR")
            if n.is_private and n.prefixlen <= (24 if n.version == 4 else 64):
                reasons.append("broad private range")
        if reasons:
            findings.append((r["GroupId"], "OUT" if r["IsEgress"] else "IN", peer, join(reasons),
                             r.get("SecurityGroupRuleId"), r.get("Description")))
    report("SECURITY GROUPS TO REVIEW  |  configured permissions", "Group|Dir|Peer|Reason|Rule|Description", findings)
    report("INTER-VPC ROUTES", "VPC|Table|Destination|Via|State",
           ((t["VpcId"], t["RouteTableId"], first(r, "DestinationCidrBlock", "DestinationIpv6CidrBlock",
             "DestinationPrefixListId"), first(r, "VpcPeeringConnectionId", "TransitGatewayId"), r["State"])
            for t in routes for r in t["Routes"] if first(r, "VpcPeeringConnectionId", "TransitGatewayId")))
    report("TRANSIT ATTACHMENT OWNERS", "Attachment|Gateway account|Resource account|Resource",
           ((a["TransitGatewayAttachmentId"], a.get("TransitGatewayOwnerId"), a.get("ResourceOwnerId"), a["ResourceId"])
            for a in aws.ec2("transit-gateway-attachments", "TransitGatewayAttachments")))
    for t in aws.ec2("transit-gateway-route-tables", "TransitGatewayRouteTables"):
        tid = t["TransitGatewayRouteTableId"]
        flag = ("--transit-gateway-route-table-id", tid)
        section("TRANSIT ROUTING  " + tid)
        for suffix, key in (("associations", "Associations"), ("propagations", "TransitGatewayRouteTablePropagations")):
            table("Type|Attachment|Resource|State", ((suffix, x.get("TransitGatewayAttachmentId"), x.get("ResourceId"), x.get("State"))
                for x in aws.read("ec2", "get-transit-gateway-route-table-" + suffix, key, *flag)))
        result = aws.call("ec2", "search-transit-gateway-routes", *flag, "--filters",
                          "Name=state,Values=active,blackhole", "--max-results", "1000") or {}
        if result.get("AdditionalRoutesAvailable"):
            aws.warn("Transit route list truncated for " + tid)
        table("Destination|Type|State|Attachments", ((first(r, "DestinationCidrBlock", "PrefixListId"), r["Type"],
              r["State"], values(r.get("TransitGatewayAttachments", []), "TransitGatewayAttachmentId"))
              for r in result.get("Routes", [])))
    report("VPC ENDPOINTS", "Endpoint|VPC|Service|Type|State|Groups",
           ((x["VpcEndpointId"], x.get("VpcId"), x.get("ServiceName"), x.get("VpcEndpointType"), x.get("State"),
             values(x.get("Groups", []), "GroupId")) for x in aws.ec2("vpc-endpoints", "VpcEndpoints")))
    for svc in aws.ec2("vpc-endpoint-service-configurations", "ServiceConfigurations"):
        sid = svc["ServiceId"]
        principals = aws.read("ec2", "describe-vpc-endpoint-service-permissions", "AllowedPrincipals", "--service-id", sid)
        table("PrivateLink service|Approval required|Allowed principals|Load balancers",
              [(sid, svc.get("AcceptanceRequired"), values(principals, "Principal"),
                join(svc.get("NetworkLoadBalancerArns", []) + svc.get("GatewayLoadBalancerArns", [])))])
    report("PRIVATELINK CONNECTIONS", "Service|Endpoint|Owner|State",
           ((x.get("ServiceId"), x.get("VpcEndpointId"), x.get("VpcEndpointOwner"), x.get("VpcEndpointState"))
            for x in aws.ec2("vpc-endpoint-connections", "VpcEndpointConnections")))
    # Exclude customer gateway configuration and tunnel credentials from CLI output.
    vpn = aws.read("ec2", "describe-vpn-connections", "VpnConnections", "--query",
                   "{VpnConnections:VpnConnections[].{Id:VpnConnectionId,CG:CustomerGatewayId,VG:VpnGatewayId,TG:TransitGatewayId,State:State,Routes:Routes}}")
    report("SITE-TO-SITE VPN", "VPN|Customer gateway|Gateway|State|Static CIDRs",
           ((v["Id"], v["CG"], first(v, "TG", "VG"), v["State"], values(v.get("Routes") or [], "DestinationCidrBlock")) for v in vpn))
    for c in aws.ec2("client-vpn-endpoints", "ClientVpnEndpoints"):
        cid = c["ClientVpnEndpointId"]
        opts = ("--client-vpn-endpoint-id", cid)
        section("CLIENT VPN  " + cid)
        table("VPC|Clients|Split tunnel|Security groups", [(c.get("VpcId"), c.get("ClientCidrBlock"), c.get("SplitTunnel"), join(c.get("SecurityGroupIds", [])))])
        table("Authorized network|All groups|Group", ((r["DestinationCidr"], r.get("AccessAll"), r.get("GroupId"))
              for r in aws.read("ec2", "describe-client-vpn-authorization-rules", "AuthorizationRules", *opts)))
        table("Route|Target|Status", ((r.get("DestinationCidr"), r.get("TargetSubnet"), r.get("Status", {}).get("Code"))
              for r in aws.read("ec2", "describe-client-vpn-routes", "Routes", *opts)))


def host(value):
    return str(value or "").lower().rstrip(".")


def dns_index(aws, public_only):
    reverse = defaultdict(set)
    zones = aws.read("route53", "list-hosted-zones", "HostedZones")
    heading = False
    for z in sorted(zones, key=lambda zone: (host(zone.get("Name")), zone.get("Config", {}).get("PrivateZone", False), zone["Id"])):
        records = []
        private = z.get("Config", {}).get("PrivateZone", False)
        if public_only and private:
            continue
        for r in aws.read("route53", "list-resource-record-sets", "ResourceRecordSets", "--hosted-zone-id", z["Id"]):
            if r["Type"] not in ("A", "AAAA", "CNAME"):
                continue
            alias = r.get("AliasTarget", {}).get("DNSName")
            for target in ([alias] if alias else [rr["Value"] for rr in r.get("ResourceRecords", [])]):
                if not public_only:
                    records.append((r["Name"], r["Type"], target))
                if not private:
                    reverse[host(target)].add(host(r["Name"]))
        if records:
            if not heading:
                section("ROUTE 53  |  configured records")
                heading = True
            domain = host(z.get("Name")) or "(unnamed)"
            scope = "private" if private else "public"
            print()
            line(f"  {domain}  |  {scope}  |  {z['Id'].split('/')[-1]}", "1;36")
            table("Name|Type|Destination", sorted(records))

    def aliases(target):
        todo = [host(target), "dualstack." + host(target)]
        found = set()
        while todo:
            for item in reverse.get(todo.pop(), set()) - found:
                found.add(item)
                todo.append(item)
        return join(sorted(found))
    return aliases


def web_acl(aws, arn):
    if not arn:
        return "unknown"
    out = aws.call("wafv2", "get-web-acl-for-resource", "--resource-arn", arn,
                   "--query", "{WebACL:WebACL.{Name:Name}}")
    if out is None:
        return "unknown"
    acl = out.get("WebACL")
    if acl is None and (not out or "WebACL" in out):
        return "none returned"
    if isinstance(acl, dict) and acl.get("Name"):
        return acl["Name"]
    aws.warn(f"Unexpected WAF response for {arn}")
    return "unknown"


def api_endpoints(aws, public_only):
    rows = []
    custom = []
    for v2 in (False, True):
        svc = "apigatewayv2" if v2 else "apigateway"
        key = "Items" if v2 else "items"
        flag = "--api-id" if v2 else "--rest-api-id"
        mappings = defaultdict(list)
        for domain in aws.read(svc, "get-domain-names", key):
            dn = domain["DomainName" if v2 else "domainName"]
            if not v2 and "PRIVATE" in domain.get("endpointConfiguration", {}).get("types", []):
                continue
            for m in aws.read(svc, "get-api-mappings" if v2 else "get-base-path-mappings", key, "--domain-name", dn):
                aid = m.get("ApiId" if v2 else "restApiId")
                mappings[aid].append((dn, m.get("ApiMappingKey" if v2 else "basePath"), m.get("Stage" if v2 else "stage")))
        for api in aws.read(svc, "get-apis" if v2 else "get-rest-apis", key):
            aid = api["ApiId" if v2 else "id"]
            private = "PRIVATE" in api.get("endpointConfiguration", {}).get("types", [])
            disabled = api.get("DisableExecuteApiEndpoint" if v2 else "disableExecuteApiEndpoint", False)
            if public_only and (private or (disabled and not mappings[aid])):
                continue
            opts = (flag, aid)
            stages = aws.read(svc, "get-stages", "Items" if v2 else "item", *opts)
            if public_only and not stages:
                continue
            for dn, base, stage in mappings[aid]:
                custom.append((aid, dn, base, stage))
            dest = api.get("ApiEndpoint") or f"{aid}.execute-api.{aws.region}.amazonaws.com"
            if disabled:
                dest = "default disabled"
            methods = []
            if v2:
                integrations = {i["IntegrationId"]: i for i in aws.read(svc, "get-integrations", key, *opts)}
                for route in aws.read(svc, "get-routes", key, *opts):
                    integ = integrations.get(route.get("Target", "").split("/")[-1], {})
                    methods.append((route["RouteKey"], route.get("AuthorizationType"), integ))
            else:
                for resource in aws.read(svc, "get-resources", key, *opts, "--embed", "methods"):
                    for verb, method in resource.get("resourceMethods", {}).items():
                        auth = method.get("authorizationType", "?") + (" + key" if method.get("apiKeyRequired") else "")
                        methods.append((verb + " " + resource["path"], auth, method.get("methodIntegration", {})))
            for stage in stages or [{}]:
                stage_name = stage.get("StageName" if v2 else "stageName")
                acl = "n/a" if v2 else stage.get("webAclArn", "none returned")
                for route, auth, integration in methods or [("-", "-", {})]:
                    uri = str(first(integration, "IntegrationUri", "uri", "IntegrationType", "type") or "-")
                    uri = re.sub(r"(https?://)[^/]*@", r"\1", uri.split("?")[0])
                    rows.append((aid, "private" if private else dest, stage_name, route, auth, uri, acl))
    report("API GATEWAY  |  configured routes, deployments and resource policies may differ",
           "API|Endpoint|Stage|Route|Auth|Integration|WAF", rows)
    report("API GATEWAY CUSTOM DOMAINS", "API|Domain|Base path|Stage", custom)


def function_urls(aws):
    rows = []
    # Only request names from CLI output. Do not retain function environment variables.
    for fn in aws.read("lambda", "list-functions", "Names", "--query", "{Names:Functions[].FunctionName}"):
        for cfg in aws.read("lambda", "list-function-url-configs", "FunctionUrlConfigs", "--function-name", fn):
            grant = "IAM"
            if cfg["AuthType"] == "NONE":
                arn = cfg.get("FunctionArn", fn)
                response = aws.call("lambda", "get-policy", "--function-name", arn, absent=("ResourceNotFoundException",))
                grant = "unknown" if response is None else "no wildcard allow seen"
                evidence = []
                for stmt in json.loads((response or {}).get("Policy", "{}")).get("Statement", []):
                    principal = stmt.get("Principal")
                    if isinstance(principal, dict):
                        principal = principal.get("AWS")
                    if stmt.get("Effect") == "Allow" and (principal == "*" or isinstance(principal, list) and "*" in principal):
                        action = stmt.get("Action", [])
                        evidence.append((join(action) if isinstance(action, list) else action) +
                                        (" (conditional)" if stmt.get("Condition") else ""))
                grant = join(evidence) or grant
            rows.append((cfg.get("FunctionArn", fn), cfg["FunctionUrl"], cfg["AuthType"], grant))
    report("LAMBDA FUNCTION URLs  |  NONE still requires an appropriate resource policy", "Function|URL|Auth|Wildcard allow actions", rows)


def managed_services(aws, public_only, aliases):
    rows = []
    def add(service, label, endpoint, mode, detail="", acl=""):
        if mode is None:
            aws.warn(f"Unknown endpoint mode for {service} {label}")
        if mode is not False or not public_only:
            rows.append((service, label, endpoint, "unknown" if mode is None else "public" if mode else "private",
                         detail, aliases(endpoint), acl))
    services = aws.read("apprunner", "list-services", "ServiceSummaryList")
    for summary in services:
        arn = summary["ServiceArn"]
        svc = aws.read("apprunner", "describe-service", "Service", "--service-arn", arn, "--query",
                       "{Service:Service.{NetworkConfiguration:NetworkConfiguration,ServiceUrl:ServiceUrl}}", kind=dict)
        if svc:
            internet = svc.get("NetworkConfiguration", {}).get("IngressConfiguration", {}).get("IsPubliclyAccessible", True)
            if internet or not public_only:
                add("App Runner", summary["ServiceName"], svc.get("ServiceUrl"), internet, summary["Status"], web_acl(aws, arn))
    for d in aws.read("opensearch", "list-domain-names", "DomainNames"):
        info = aws.read("opensearch", "describe-domain", "DomainStatus", "--domain-name", d["DomainName"], kind=dict)
        if info:
            endpoint = info.get("Endpoint") or info.get("EndpointV2") or join(info.get("Endpoints", {}).values())
            add("OpenSearch", d["DomainName"], endpoint, not info.get("VPCOptions", {}).get("VPCId"), "check access policy")
    for d in aws.read("redshift", "describe-clusters", "Clusters"):
        ep = d.get("Endpoint", {})
        add("Redshift", d["ClusterIdentifier"], ep.get("Address"), d.get("PubliclyAccessible"), ep.get("Port"))
    for d in aws.read("redshift-serverless", "list-workgroups", "workgroups"):
        ep = d.get("endpoint", {})
        add("Redshift Serverless", d["workgroupName"], ep.get("address"), d.get("publiclyAccessible"), ep.get("port"))
    for s in aws.read("transfer", "list-servers", "Servers"):
        sid = s["ServerId"]
        d = aws.read("transfer", "describe-server", "Server", "--server-id", sid, kind=dict)
        if d:
            details = d.get("EndpointDetails", {})
            internet = d["EndpointType"] == "PUBLIC" or bool(details.get("AddressAllocationIds"))
            add("Transfer", sid, f"{sid}.server.transfer.{aws.region}.amazonaws.com", internet,
                join(d.get("Protocols", [])) + " " + d.get("State", ""))
    report("MANAGED ENDPOINT SETTINGS  |  service policies, lifecycle and network restrictions may apply",
           "Service|Resource|Endpoint|Mode|Detail|DNS|WAF", rows)


def edge_services(aws, aliases, public_only):
    rows = []
    data = aws.read("cloudfront", "list-distributions", "DistributionList", kind=dict)
    for d in data.get("Items", []):
        if public_only and not d.get("Enabled"):
            continue
        behaviors = [d.get("DefaultCacheBehavior", {})] + d.get("CacheBehaviors", {}).get("Items", [])
        for origin in d["Origins"]["Items"]:
            paths = [b.get("PathPattern", "*") for b in behaviors if b.get("TargetOriginId") == origin["Id"]]
            for group in d.get("OriginGroups", {}).get("Items", []):
                if any(m["OriginId"] == origin["Id"] for m in group["Members"]["Items"]):
                    paths.extend(b.get("PathPattern", "*") for b in behaviors if b.get("TargetOriginId") == group["Id"])
            rows.append((d["Id"], d["Enabled"], d["DomainName"], join(d.get("Aliases", {}).get("Items", [])),
                         aliases(d["DomainName"]), join(paths) or "unreferenced", origin.get("DomainName"),
                         d.get("WebACLId") or "none"))
    report("CLOUDFRONT  |  global distributions and origins", "ID|Enabled|Domain|Aliases|Route 53|Paths|Origin|WAF", rows)


def accelerators(aws, aliases, public_only):
    rows = []
    for prefix in ("", "custom-routing-"):
        def get(obj, key, *args):
            return aws.read("globalaccelerator", "list-" + prefix + obj, key, *args)
        for a in get("accelerators", "Accelerators"):
            if public_only and not a.get("Enabled"):
                continue
            front = (a["Name"], a["Enabled"], a.get("DnsName"), aliases(a.get("DnsName")),
                     join(addr for s in a.get("IpSets", []) for addr in s.get("IpAddresses", [])))
            listeners = get("listeners", "Listeners", "--accelerator-arn", a["AcceleratorArn"])
            if not listeners:
                rows.append(front + ("-", "-", "-"))
            for l in listeners:
                ports = join(f"{r['FromPort']}-{r['ToPort']}" for r in l.get("PortRanges", []))
                for g in get("endpoint-groups", "EndpointGroups", "--listener-arn", l["ListenerArn"]) or [{}]:
                    rows.append(front + (l.get("Protocol", "custom") + " " + ports, g.get("EndpointGroupRegion"),
                                         values(g.get("EndpointDescriptions", []), "EndpointId")))
    report("GLOBAL ACCELERATOR  |  configured endpoints", "Name|Enabled|Domain|DNS|IPs|Listener|Region|Targets", rows)


def block_settings(result, key):
    if result is None:
        return None
    d = result.get(key, {})
    return tuple(bool(d.get(k)) for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"))


def buckets(aws, account, regions, public_only):
    items = aws.read("s3api", "list-buckets", "Buckets")
    if not items:
        return
    missing = ("NoSuchPublicAccessBlockConfiguration",)
    top = block_settings(aws.call("s3control", "get-public-access-block", "--account-id", account,
                                  absent=missing), "PublicAccessBlockConfiguration")
    rows = []
    clients = {}
    for item in items:
        bucket = item["Name"]
        opts = ("--bucket", bucket, "--expected-bucket-owner", account)
        region = item.get("BucketRegion")
        if not region:
            result = aws.call("s3api", "get-bucket-location", *opts)
            if result is None:
                rows.append((bucket, "unknown", "?", "?", "?", "?"))
                continue
            region = result.get("LocationConstraint") or "us-east-1"
            if region == "EU":
                region = "eu-west-1"
        if region not in regions:
            continue
        if region not in clients:
            clients[region] = AWS(region, aws.profile)
        client = clients[region]
        local = block_settings(client.call("s3api", "get-public-access-block", *opts, absent=missing),
                               "PublicAccessBlockConfiguration")
        bits = tuple(a or b for a,b in zip(top,local)) if top is not None and local is not None else None
        policy = client.call("s3api", "get-bucket-policy-status", *opts, absent=("NoSuchBucketPolicy",))
        acl = client.call("s3api", "get-bucket-acl", *opts)
        grants = [g["Grantee"]["URI"].split("/")[-1] + "/" + g["Permission"] for g in (acl or {}).get("Grants", [])
                  if g.get("Grantee", {}).get("URI", "").endswith(("/AllUsers", "/AuthenticatedUsers"))]
        flag = policy.get("PolicyStatus", {}).get("IsPublic", False) if policy is not None else None
        if public_only and not (flag or grants or flag is None or acl is None or bits is None or not all(bits)):
            continue
        def fmt(flags):
            return "".join("Y" if b else "N" for b in flags) if flags is not None else "????"
        rows.append((bucket, region, fmt(local), fmt(bits), "unknown" if flag is None else flag,
                     join(grants) if acl is not None else "unknown"))
    for client in clients.values():
        aws.issues.update(client.issues)
    section("S3  |  bucket settings, not object-level access")
    line("  Flags in order: block public ACLs, ignore public ACLs, block public policies, restrict public buckets.")
    line("  Combined = account + bucket. Organization controls, access points and individual objects are outside scope.")
    line("  Account flags " + ("".join("Y" if x else "N" for x in top) if top is not None else "unknown"))
    table("Bucket|Region|Bucket flags|Combined|Public policy|ACL grants", rows)


def review(aws, title, function, *args):
    try:
        return function(aws, *args)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
        aws.warn(f"{title} incomplete in {aws.region}: {exc}")
        return None


def inventory(aws, public_only, aliases, account):
    """Keep the data and cached network decisions scoped to this region."""
    read, ec2, warn = aws.read, aws.ec2, aws.warn
    routes = ec2("route-tables", "RouteTables")
    acl_list = ec2("network-acls", "NetworkAcls")
    igws = ec2("internet-gateways", "InternetGateways")
    rules = ec2("security-group-rules", "SecurityGroupRules")
    interfaces = ec2("network-interfaces", "NetworkInterfaces")
    instances = {i["InstanceId"]: i for r in ec2("instances", "Reservations") for i in r["Instances"]}
    dbs = read("rds", "describe-db-instances", "DBInstances")
    clusters = {}
    active_clusters = set()
    for cluster_name in read("eks", "list-clusters", "clusters"):
        item = read("eks", "describe-cluster", "cluster", "--name", cluster_name, kind=dict)
        if item and item.get("status") == "ACTIVE":
            active_clusters.add(cluster_name)
        if item:
            clusters[cluster_name] = item["resourcesVpcConfig"]
    balancers = [(api, lb) for api, key in (("elb", "LoadBalancerDescriptions"), ("elbv2", "LoadBalancers"))
                 for lb in read(api, "describe-load-balancers", key)]
    listeners_by_lb = []
    public_listeners = []
    for api, lb in balancers:
        eligible = lb.get("Scheme") == "internet-facing" and (
            api == "elb" or lb.get("State", {}).get("Code") in ("active", "active_impaired"))
        if public_only and not eligible:
            continue
        if api == "elbv2":
            listeners = read(api, "describe-listeners", "Listeners", "--load-balancer-arn", lb["LoadBalancerArn"])
            subs = [z["SubnetId"] for z in lb.get("AvailabilityZones", [])]
        else:
            listeners = [x["Listener"] for x in lb.get("ListenerDescriptions", [])]
            subs = lb.get("Subnets", [])
        listeners_by_lb.append((lb, listeners, subs))
        if eligible:
            public_listeners.append((lb, listeners, subs))

    subnets={s["SubnetId"]:s for s in ec2("subnets","Subnets")}
    gateways={a["VpcId"]:g["InternetGatewayId"] for g in igws
              for a in g["Attachments"] if a.get("State")=="available"}
    tables={}; mains={}; edge=set()
    for rt in routes:
        for a in rt["Associations"]:
            if a.get("Main"): mains[rt["VpcId"]]=rt
            if a.get("SubnetId"): tables[a["SubnetId"]]=rt
            if a.get("GatewayId"): edge.add(a["GatewayId"])
    acls={a["SubnetId"]:acl for acl in acl_list for a in acl["Associations"]}

    sg_info = {x["GroupId"]: x for x in ec2("security-groups", "SecurityGroups")}
    if not public_only:
        sg = sg_info
        show_vpcs(aws, subnets, sg)
        show_resources(aws, rules, instances, interfaces, dbs, clusters, balancers, sg)
        for lb, listeners, subs in listeners_by_lb:
            show_lb(aws, lb, listeners, subs)
        show_routes(aws, subnets, tables, mains, acls, routes, acl_list, igws)
        review(aws, "Private connectivity", trust, account, rules, routes, sg_info)
        review(aws, "Firewalls", firewalls)
        section("PUBLIC ACCESS SUMMARY  |  Static TCP/UDP paths. No live probes.")

    def networks(obj):
        pl=obj.get("PrefixListId") or obj.get("DestinationPrefixListId")
        if pl:
            return [ip.ip_network(item["Cidr"]) for item in aws.prefix_entries(pl)]
        return [ip.ip_network(obj[k]) for k in ("CidrIpv4","CidrIpv6","CidrBlock","Ipv6CidrBlock",
                "DestinationCidrBlock","DestinationIpv6CidrBlock") if obj.get(k)]

    groups=defaultdict(list)
    for rule in rules:
        if not rule["IsEgress"]: groups[rule["GroupId"]].append(rule)

    @lru_cache(None)
    def path(subnet,family,proto):
        s=subnets.get(subnet)
        if not s:
            warn("Missing subnet metadata"); return
        mode=s.get("BlockPublicAccessStates",{}).get("InternetGatewayBlockMode")
        if mode in ("block-ingress","block-bidirectional"): return
        if mode!="off":
            warn("Unknown subnet Block Public Access state. Use a current AWS CLI v2."); return
        vpc=s["VpcId"]
        igw=gateways.get(vpc)
        if not igw: return
        if igw in edge:
            warn("Custom internet gateway ingress routing requires separate review"); return
        table=tables.get(subnet,mains.get(vpc))
        acl=acls.get(subnet)
        if not table or not acl:
            warn("Missing route table or network ACL association"); return
        routes=[]
        for r in table["Routes"]:
            nets=networks(r)
            if r.get("DestinationPrefixListId") and not nets: return
            for n in nets:
                if n.version==family:
                    routes.append((n,r.get("State")=="active" and r.get("GatewayId")==igw))
        if not any(ok for n,ok in routes): return
        routes.sort(key=lambda t:(-t[0].prefixlen,t[1]))
        rules=[(n,e["Egress"],e["RuleAction"],ports(e,True))
               for e in sorted(acl["Entries"],key=lambda x:x["RuleNumber"])
               if str(e["Protocol"]) in ("-1",proto) for n in networks(e) if n.version==family]
        boundaries=[x for n in reserved+[v6]+[r[0] for r in routes+rules] if n.version==family for x in span(n)]
        return routes,rules,boundaries,table["RouteTableId"],acl["NetworkAclId"]

    @lru_cache(maxsize=16384)
    def allowed(subnet,source,proto,low,high):
        config=path(subnet,source.version,proto)
        if not config: return ()
        routes,rules,bounds,rt,acl=config
        address=ip.IPv4Address if source.version==4 else ip.IPv6Address
        # Partition by source first, then by destination port. Each cell has
        # a constant route, matching ACL and valid client return-port decision.
        pieces = []
        for a,b in segments(*span(source),bounds):
            remote=address(a)
            if not public(remote):
                continue
            accepted = []
            if next((ok for net,ok in routes if remote in net),False):
                inbound=[]; outbound=[]
                for net,out,action,port in rules:
                    if remote in net: (outbound if out else inbound).append((action,port))
                if acl_allowed(outbound,1024,65536):
                    accepted = acl_allowed(inbound,low,high)
            pieces.append((a,b,accepted))
        cuts = [p for _,_,ranges in pieces for pair in ranges for p in pair]
        results = []
        for lo,hi in segments(low,high,cuts):
            passed, failed = [], []
            for a,b,ranges in pieces:
                ok = any(start <= lo < end for start,end in ranges)
                (passed if ok else failed).append((a,b))
            if passed:
                src = effective(source, (passed,failed))
                if results and results[-1][1] == lo and results[-1][-1] == src:
                    lo = results.pop()[0]
                results.append((lo,hi,rt,acl,src))
        return results

    rows=set()
    def check(label,subnet,family,sgs,listener=None,no_sg=False):
        if not sgs and not no_sg:
            warn("Missing security group association for " + label)
            return False
        found = False
        for gid in sgs or ["NLB without SG"]:
            entries=groups[gid] if sgs else [{"IpProtocol":"-1","CidrIpv4":"0.0.0.0/0","CidrIpv6":"::/0"}]
            for rule in entries:
                for proto,title in (("6","tcp"),("17","udp")):
                    if rule["IpProtocol"] not in ("-1",proto,title): continue
                    lo,hi=ports(rule)
                    if listener:
                        transport,port=listener
                        if proto!=transport or not lo<=port<hi: continue
                        lo,hi=port,port+1
                    for source in networks(rule):
                        if source.version!=family: continue
                        for a,b,rt,acl,src in allowed(subnet,source,proto,lo,hi):
                            found = True
                            service=title+"/"+(str(a) if b==a+1 else f"{a}-{b-1}")
                            rows.add((label,service,str(source),src,gid,sg_info.get(gid,{}).get("GroupName") or "-",
                                      rule.get("Description") or "-",subnet,rt,acl))
        return found

    public_enis = []
    known_ips = set()
    for e in interfaces:
        addresses = {p.get("Association", {}).get("PublicIp") for p in e.get("PrivateIpAddresses", [])}
        addresses.add(e.get("Association", {}).get("PublicIp"))
        addresses.discard(None)
        addresses.update(p["Ipv6Address"] for p in e.get("Ipv6Addresses", []) if public(ip.ip_address(p["Ipv6Address"])))
        if addresses:
            known_ips.update(addresses)
            public_enis.append((e, sorted(addresses)))
    tasks = task_names(aws) if any("InstanceId" not in e.get("Attachment", {}) and
             e.get("Description") != "RDSNetworkInterface" and e.get("InterfaceType", "interface") in ("interface", "branch")
             for e,_ in public_enis) else {}
    eni_rows, unknown, dns_rows, links, backend = [], [], [], [], []
    for e,addresses in public_enis:
        eid = e["NetworkInterfaceId"]
        typ = e.get("InterfaceType","interface")
        desc = e.get("Description","")
        iid = e.get("Attachment",{}).get("InstanceId")
        label = tasks.get(eid) or ("EC2 " + iid if iid else "")
        if not label:
            if typ == "nat_gateway": label = "NAT (outbound)"
            elif desc.startswith("ELB ") or typ in ("network_load_balancer", "load_balancer"): label = "Load balancer"
            elif desc == "RDSNetworkInterface": label = "RDS"
            else: label = "Unclassified"
        record = (eid, join(addresses), label, typ, desc, values(e.get("Groups",[]),"GroupId"), e.get("Status"))
        if label == "Unclassified":
            unknown.append(record)
        else:
            eni_rows.append(record)
        for addr in addresses:
            if aliases(addr):
                dns_rows.append((eid,addr,aliases(addr)))
    for item in ec2("addresses","Addresses"):
        if item.get("PublicIp") not in known_ips:
            eni_rows.append((item.get("NetworkInterfaceId"),item.get("PublicIp"),
                "EIP association" if item.get("AssociationId") else "Unassociated EIP","EIP",item.get("AllocationId"),"-","-"))

    # Resolve standby pairs after all primary candidates, independent of ENI order.
    primary_enis = defaultdict(list)
    secondary_enis = defaultdict(list)
    for e,addresses in public_enis:
        if e.get("Status")!="in-use": continue
        families = {ip.ip_address(x).version for x in addresses}
        sid = e.get("SubnetId")
        if not sid:
            warn("Public interface lacks subnet metadata " + e["NetworkInterfaceId"])
            continue
        sgs = sorted(g["GroupId"] for g in e.get("Groups", []))
        iid=e.get("Attachment",{}).get("InstanceId")
        if e["NetworkInterfaceId"] in tasks:
            for family in families:
                check(tasks[e["NetworkInterfaceId"]],sid,family,sgs)
        elif iid:
            inst=instances.get(iid)
            if not inst:
                warn("Unresolved EC2 attachment"); continue
            if inst["State"]["Name"]!="running": continue
            name=next((x["Value"] for x in inst.get("Tags",[]) if x["Key"]=="Name"),"")
            for family in families: check("EC2 "+iid+" "+name,sid,family,sgs)
        elif e.get("Description")=="RDSNetworkInterface":
            # Keep the ENI as identity. Never infer a DB port from SG rules.
            eni=e["NetworkInterfaceId"]
            az=e.get("AvailabilityZone")
            context=f"RDS {eni}  {sid}  {az or '?'}  SG={','.join(sgs) or '-'}"
            candidates=dbs
            for reason,test in [
                ("no matching security group set",lambda d: sorted(g["VpcSecurityGroupId"] for g in d.get("VpcSecurityGroups",[]))==sgs),
                ("subnet absent from DB subnet groups",lambda d: any(s["SubnetIdentifier"]==sid for s in d.get("DBSubnetGroup",{}).get("Subnets",[]))),
                ("no matching primary AZ",lambda d: az and d.get("AvailabilityZone")==az),
                ("no public DB match",lambda d: d.get("PubliclyAccessible")),
                ("no available DB match",lambda d: d.get("DBInstanceStatus")=="available")]:
                matches=[d for d in candidates if test(d)]
                if not matches:
                    if not dbs: reason="no DB instances returned"
                    elif reason == "no matching primary AZ" and az:
                        secondary = [d for d in candidates if d.get("SecondaryAvailabilityZone") == az]
                        if len(secondary) == 1:
                            db = secondary[0]
                            if (db.get("MultiAZ") and not db.get("DBClusterIdentifier")
                                    and db.get("PubliclyAccessible") and db.get("DBInstanceStatus") == "available"
                                    and db.get("AvailabilityZone") and db.get("Endpoint", {}).get("Port")):
                                secondary_enis[db["DBInstanceIdentifier"]].append((eni, az, context))
                                break
                        if secondary:
                            reason += " (secondary AZ matches, standby unverified)"
                    warn(context+" - "+reason)
                    break
                candidates=matches
            else:
                dbports={d.get("Endpoint",{}).get("Port") for d in candidates}
                if None in dbports or len(dbports)!=1:
                    reason="missing endpoint port" if None in dbports else "conflicting endpoint ports"
                    details=", ".join(d["DBInstanceIdentifier"]+"="+str(d.get("Endpoint",{}).get("Port","?")) for d in candidates)
                    warn(context+" - "+reason+" ("+details+")")
                    continue
                if len(candidates) == 1 and az and sgs:
                    primary_enis[candidates[0]["DBInstanceIdentifier"]].append(eni)
                for family in families: check("RDS "+eni,sid,family,sgs,("6",next(iter(dbports))))

    # Metadata correlation is an inference. Cluster readers can serve traffic.
    for db_id, possible in secondary_enis.items():
        primaries = primary_enis[db_id]
        for eni, az, context in possible:
            if len(primaries) == len(possible) == 1:
                line(f"  INFO - RDS {eni} ({az}) likely Multi-AZ standby for {db_id}. "
                     f"Excluded from active paths. Matched primary ENI {primaries[0]}.", 36)
            else:
                warn(f"{context} - standby unverified for {db_id} "
                     f"({len(primaries)} primary and {len(possible)} standby candidates)")

    for lb, listeners, subs in public_listeners:
        kind=lb.get("Type","classic")
        families={"ipv4":[4],"dualstack":[4,6],"dualstack-without-public-ipv4":[6]}.get(lb.get("IpAddressType","ipv4"),[])
        for l in listeners:
            matched = False
            protocol=l["Protocol"].upper()
            for proto,options in (("6",("TCP","TCP_UDP","TCP_QUIC","HTTP","HTTPS","TLS","SSL")),
                                  ("17",("UDP","TCP_UDP","TCP_QUIC","QUIC"))):
                if protocol not in options: continue
                for family in families:
                    for sid in subs:
                        matched |= check(kind+" "+lb["LoadBalancerName"],sid,family,lb.get("SecurityGroups",[]),
                              (proto,l.get("Port",l.get("LoadBalancerPort"))),kind=="network")

            if matched:
                front = (kind + " " + lb["LoadBalancerName"], str(protocol) + "/" + str(l.get("Port", l.get("LoadBalancerPort"))))
                try:
                    for item in backend_rows(aws,lb,l,instances):
                        backend.append(front + item)
                except (KeyError, ValueError, TypeError, AttributeError) as exc:
                    warn(f"Backend mapping incomplete for {front[0]} {front[1]} - {exc}")
        arn = lb.get("LoadBalancerArn")
        acl = web_acl(aws, arn) if kind == "application" else "n/a"
        links.append((lb["LoadBalancerName"], kind, lb.get("DNSName"), aliases(lb.get("DNSName")), acl))
    if rows:
        line("DIRECT INTERNET PATHS  |  Effective source covers public addresses only. Client ports 1024-65535.", "1;34")
        table("Resource|Service|SG source|Effective source|Group|SG name|Rule description|Subnet|Route table|ACL", sorted(rows))
    report("LISTENER BACKENDS  |  configured actions and registered targets, delivery unverified",
           "Load balancer|Listener|Rule|Target group|Backend|Port|Health",backend)
    report("INTERNET-FACING LOAD BALANCERS  |  configuration", "Name|Type|DNS|Route 53|WAF", links)
    for d in dbs:
        addr = d.get("Endpoint",{}).get("Address")
        if addr and d.get("PubliclyAccessible") and aliases(addr):
            dns_rows.append((d["DBInstanceIdentifier"],addr,aliases(addr)))
    report("PUBLIC DNS LINKS", "Resource|Destination|Route 53",dns_rows)
    header = "ENI|Addresses|Resource|Type|Description|Groups|Status"
    report("UNCLASSIFIED PUBLIC INTERFACES  |  reachability unknown",header,unknown)
    if public_only:
        eni_rows = [r for r in eni_rows if r[2] not in ("NAT (outbound)", "Unassociated EIP")]
    report("PUBLIC ADDRESS INVENTORY  |  address assignment alone does not establish access",header,eni_rows)
    managed = []
    for cluster_name, cfg in clusters.items():
        if cluster_name not in active_clusters or not cfg["endpointPublicAccess"]:
            continue
        for src in cfg["publicAccessCidrs"]:
            net = ip.ip_network(src)
            cuts = [v for n in reserved + [v6] if n.version == net.version for v in span(n)]
            if any(public(type(net.network_address)(a)) for a, _ in segments(*span(net), cuts)):
                managed.append((cluster_name, "tcp/443", src))
    if managed:
        line("EKS PUBLIC API  |  AWS-managed endpoint, separate from subnet routing", "1;34")
        table("Cluster|Service|Public access CIDR", managed)
    if not rows and not managed:
        line("  No matching direct TCP/UDP or EKS paths in evaluated data.", 1)
    if unknown:
        line(f"  Review {len(unknown)} unclassified public interface(s) separately.", "1;33")


def completion_summary(started, regions, failures):
    minutes, seconds = divmod(int(time.monotonic() - started), 60)
    completed = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    status = "FINISHED WITH WARNINGS" if failures else "FINISHED"
    print()
    line(f"========== {status} ==========", "1;33" if failures else "1;32")
    line(f"Regions reviewed: {len(set(regions))}")
    line(f"Issues:           {failures}")
    line(f"Duration:         {minutes}m {seconds:02d}s")
    line(f"Completed:        {completed}")


def main():
    started = time.monotonic()
    global color, width
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--profile", help="AWS CLI profile")
    parser.add_argument("--public-only", action="store_true", help="Public paths, address inventory, managed endpoints and S3 review")
    parser.add_argument("--wide", action="store_true", help="Do not wrap tables")
    parser.add_argument("--color", action="store_const", const="always", dest="mode")
    parser.add_argument("--no-color", action="store_const", const="never", dest="mode")
    parser.add_argument("regions", nargs="*", help="Default: all enabled regions")
    argv = [{"--color=always": "--color", "--color=never": "--no-color"}.get(x, x) for x in sys.argv[1:]]
    args = parser.parse_intermixed_args(argv)
    if args.profile == "":
        parser.error("Missing profile name")
    for region in args.regions:
        if not re.fullmatch(r"[a-z]{2}-[a-z0-9-]+-[0-9]+", region):
            parser.error(f"Invalid region {region!r}")
    color = args.mode == "always" or (args.mode is None and sys.stdout.isatty()
             and not os.getenv("NO_COLOR") and os.getenv("TERM") != "dumb")
    width = 100000 if args.wide else max(64, shutil.get_terminal_size((120, 24)).columns)
    os.environ.update(AWS_PAGER="", AWS_CLI_AUTO_PROMPT="off")
    if not shutil.which("aws"):
        parser.error("AWS CLI v2 is required on PATH")
    if args.public_only:
        line("PUBLIC ONLY  |  Static TCP/UDP paths from at least one public source. No live probes.", "1;34")
        line("Direct checks: EC2, ECS, LB listeners, identifiable RDS interfaces and EKS. Other tables show configuration.", "1;34")
        line("Assumes client ports 1024-65535. Host firewalls, WAF enforcement and backend delivery are outside path analysis.", "1;34")
    home = AWS(os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-east-1", args.profile)
    identity = home.call("sts", "get-caller-identity")
    if not identity or not identity.get("Account") or not identity.get("Arn"):
        home.warn("Cannot verify AWS identity")
        return 2
    line(f"AWS account {identity['Account']}  |  {identity['Arn']}", "1;36")
    print(datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    regions = args.regions or sorted(r["RegionName"] for r in home.ec2("regions", "Regions"))
    if not regions:
        home.warn("No regions returned")
        return 2
    account = identity["Account"]
    global_aws = AWS("us-east-1", args.profile)
    ga = AWS("us-west-2", args.profile)
    catalog = RegionalCatalog(global_aws)
    line("Global DNS and edge services cover the account. Regional checks and S3 use selected regions.", 90)
    line("Managed service tables show configuration. Public endpoints may require authentication.", 90)
    aliases = review(global_aws, "Route 53", dns_index, args.public_only) or (lambda target: "unknown")
    failures = 0
    for region in regions:
        print()
        line(f"========== {region} ==========", "1;36")
        aws = AWS(region, args.profile, catalog)
        review(aws, "VPC analysis", inventory, args.public_only, aliases, account)
        review(aws, "API Gateway", api_endpoints, args.public_only)
        review(aws, "Lambda URLs", function_urls)
        review(aws, "Managed endpoints", managed_services, args.public_only, aliases)
        if aws.issues:
            failures += len(aws.issues)
            line(f"  INCOMPLETE - {len(aws.issues)} distinct issue(s) in {region}. Results above are partial.", "1;31")
    section("GLOBAL SERVICES AND S3")
    review(global_aws, "CloudFront", edge_services, aliases, args.public_only)
    review(ga, "Global Accelerator", accelerators, aliases, args.public_only)
    review(global_aws, "S3", buckets, account, regions, args.public_only)
    if not args.public_only:
        review(global_aws, "CloudFront WAF", waf, "CLOUDFRONT")
    failures += len(global_aws.issues) + len(ga.issues)
    if failures:
        line(f"INCOMPLETE: {failures} collection or analysis issue(s).", "1;31")
    completion_summary(started, regions, failures)
    return 2 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        os._exit(0)
    except KeyboardInterrupt:
        sys.exit(130)
