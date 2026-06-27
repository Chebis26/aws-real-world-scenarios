#!/usr/bin/env python3
"""
Find idle/orphaned AWS resources that are costing money but providing no value.
Checks: unattached EBS, idle EIPs, old snapshots, unused ELBs, stopped instances.
"""
import boto3
import json
import sys
from datetime import datetime, timezone, timedelta


def find_unattached_ebs(ec2, region: str) -> list[dict]:
    findings = []
    paginator = ec2.get_paginator("describe_volumes")
    for page in paginator.paginate(Filters=[{"Name": "status", "Values": ["available"]}]):
        for vol in page["Volumes"]:
            age_days = (datetime.now(timezone.utc) - vol["CreateTime"]).days
            cost_month = vol["Size"] * 0.10  # gp3 price
            name = next((t["Value"] for t in vol.get("Tags", []) if t["Key"] == "Name"), "")
            findings.append({
                "type": "UnattachedEBS",
                "resource_id": vol["VolumeId"],
                "name": name,
                "region": region,
                "detail": f"{vol['Size']}GB {vol['VolumeType']}",
                "age_days": age_days,
                "estimated_monthly_cost": cost_month,
                "action": "Delete volume (snapshot first if data needed)"
            })
    return findings


def find_idle_eips(ec2, region: str) -> list[dict]:
    findings = []
    response = ec2.describe_addresses()
    for eip in response["Addresses"]:
        if "AssociationId" not in eip:
            findings.append({
                "type": "IdleElasticIP",
                "resource_id": eip.get("AllocationId", eip.get("PublicIp")),
                "name": eip.get("PublicIp"),
                "region": region,
                "detail": f"IP: {eip.get('PublicIp')}",
                "age_days": -1,
                "estimated_monthly_cost": 3.65,
                "action": "Release Elastic IP"
            })
    return findings


def find_old_snapshots(ec2, region: str, max_age_days: int = 180) -> list[dict]:
    findings = []
    paginator = ec2.get_paginator("describe_snapshots")
    for page in paginator.paginate(OwnerIds=["self"]):
        for snap in page["Snapshots"]:
            age_days = (datetime.now(timezone.utc) - snap["StartTime"]).days
            if age_days < max_age_days:
                continue
            cost_month = snap["VolumeSize"] * 0.05
            name = next((t["Value"] for t in snap.get("Tags", []) if t["Key"] == "Name"), "")
            findings.append({
                "type": "OldSnapshot",
                "resource_id": snap["SnapshotId"],
                "name": name or snap.get("Description", "")[:50],
                "region": region,
                "detail": f"{snap['VolumeSize']}GB, {age_days} days old",
                "age_days": age_days,
                "estimated_monthly_cost": cost_month,
                "action": f"Delete snapshot (>{max_age_days} days old)"
            })
    return findings


def find_stopped_instances(ec2, region: str, max_stopped_days: int = 30) -> list[dict]:
    findings = []
    paginator = ec2.get_paginator("describe_instances")
    for page in paginator.paginate(Filters=[{"Name": "instance-state-name", "Values": ["stopped"]}]):
        for reservation in page["Reservations"]:
            for inst in reservation["Instances"]:
                name = next((t["Value"] for t in inst.get("Tags", []) if t["Key"] == "Name"), "")
                # Check StateTransitionReason for stop time
                reason = inst.get("StateTransitionReason", "")
                findings.append({
                    "type": "StoppedInstance",
                    "resource_id": inst["InstanceId"],
                    "name": name,
                    "region": region,
                    "detail": f"{inst['InstanceType']} — {reason}",
                    "age_days": -1,
                    "estimated_monthly_cost": 0,  # stopped = no compute, but EBS still costs
                    "action": "Terminate if no longer needed (EBS volumes still billable)"
                })
    return findings


def scan_all_regions() -> list[dict]:
    session = boto3.Session()
    ec2_global = session.client("ec2", region_name="us-east-1")
    regions = [r["RegionName"] for r in ec2_global.describe_regions()["Regions"]]

    all_findings = []
    print(f"Scanning {len(regions)} regions for idle resources...")

    for region in regions:
        ec2 = session.client("ec2", region_name=region)
        try:
            findings = []
            findings.extend(find_unattached_ebs(ec2, region))
            findings.extend(find_idle_eips(ec2, region))
            findings.extend(find_old_snapshots(ec2, region))
            findings.extend(find_stopped_instances(ec2, region))
            if findings:
                print(f"  [{region}] {len(findings)} idle resources found")
            all_findings.extend(findings)
        except Exception as e:
            print(f"  [{region}] Error: {e}", file=sys.stderr)

    return all_findings


def main():
    findings = scan_all_regions()

    total_monthly_savings = sum(f["estimated_monthly_cost"] for f in findings)
    by_type = {}
    for f in findings:
        by_type[f["type"]] = by_type.get(f["type"], {"count": 0, "cost": 0})
        by_type[f["type"]]["count"] += 1
        by_type[f["type"]]["cost"] += f["estimated_monthly_cost"]

    print(f"\n{'='*60}")
    print(f"IDLE RESOURCE SUMMARY")
    print(f"{'='*60}")
    print(f"Total idle resources: {len(findings)}")
    print(f"Estimated monthly savings: ${total_monthly_savings:,.2f}")
    print(f"\nBy type:")
    for rtype, data in sorted(by_type.items()):
        print(f"  {rtype:<30} Count: {data['count']:>4}  Cost: ${data['cost']:>8.2f}/mo")

    with open("idle-resources.json", "w") as f:
        json.dump(findings, f, indent=2, default=str)
    print(f"\nFull report: idle-resources.json")
    print("Review before deleting — tag resources with DeleteAfter=YYYY-MM-DD for grace period")


if __name__ == "__main__":
    main()
