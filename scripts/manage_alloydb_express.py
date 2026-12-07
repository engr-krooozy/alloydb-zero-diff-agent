#!/usr/bin/env python3
"""
Provision, inspect, or tear down a Google Cloud AlloyDB Express cluster ($0 monthly free tier)
via the official AlloyDB v1beta REST API using `gcloud auth print-access-token`.

Works reliably across all gcloud SDK versions without needing `gcloud components install beta`.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any


def _get_token(account: str | None) -> str:
    cmd = ["gcloud", "auth", "print-access-token"]
    if account:
        cmd.append(f"--account={account}")
    return subprocess.check_output(cmd, text=True).strip()


def _detect_caller_ip() -> str:
    return urllib.request.urlopen("https://api.ipify.org", timeout=10).read().decode("utf-8").strip()


class AlloyDBClient:
    def __init__(self, project: str, account: str | None = None):
        self.project = project
        self.account = account
        self.token = _get_token(account)

    def call(self, method: str, path_or_url: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        url = (
            path_or_url
            if path_or_url.startswith("https://")
            else f"https://alloydb.googleapis.com/v1beta/{path_or_url.lstrip('/')}"
        )
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "x-goog-user-project": self.project,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw_error": raw}
            return exc.code, parsed

    def wait_operation(self, op_name: str, label: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        while True:
            code, res = self.call("GET", op_name)
            if code != 200:
                raise RuntimeError(f"Failed polling operation {op_name} (HTTP {code}): {res}")
            if res.get("done"):
                elapsed = round(time.perf_counter() - t0, 2)
                if "error" in res:
                    raise RuntimeError(f"{label} failed after {elapsed}s: {res['error']}")
                print(f"    [OK] {label} completed in {elapsed}s")
                return res
            time.sleep(1.5)


def cmd_up(args: argparse.Namespace) -> None:
    client = AlloyDBClient(project=args.project, account=args.account)
    raw_ip = args.allow_ip or _detect_caller_ip()
    caller_cidr = raw_ip if "/" in raw_ip else f"{raw_ip}/32"
    caller_ip = caller_cidr.split("/")[0]
    password = args.password or os.getenv("DB_PASSWORD") or ("PgExpr_" + secrets.token_urlsafe(14) + "9!")

    candidate_regions = (
        [args.region]
        if args.region
        else ["europe-west2", "us-west1", "asia-northeast1", "asia-southeast1"]
    )
    chosen_region: str | None = None
    cluster_elapsed = 0.0

    print(f"==> Allowing direct Public DNS access from {caller_cidr}")
    for region in candidate_regions:
        print(f"==> Creating AlloyDB Express cluster '{args.cluster}' in {region}...")
        t0 = time.perf_counter()
        code, res = client.call(
            "POST",
            f"projects/{args.project}/locations/{region}/clusters?clusterId={args.cluster}",
            {
                "databaseVersion": "POSTGRES_18",
                "expressConfig": {"enabled": True},
                "initialUser": {"user": "postgres", "password": password},
            },
        )
        if code in (200, 201):
            try:
                client.wait_operation(res["name"], f"Cluster '{args.cluster}' ({region})")
                cluster_elapsed = round(time.perf_counter() - t0, 2)
                chosen_region = region
                break
            except RuntimeError as exc:
                print(f"    Region {region} cluster op failed ({exc}); trying next region...")
                continue
        if code == 409:
            print(f"    Cluster '{args.cluster}' already exists in {region}; reusing.")
            chosen_region = region
            break
        print(f"    Region {region} returned HTTP {code}: {json.dumps(res)[:350]}")

    if not chosen_region:
        sys.exit("ERROR: Could not create AlloyDB Express cluster in candidate regions.")

    inst_base = f"projects/{args.project}/locations/{chosen_region}/clusters/{args.cluster}/instances"
    code_get, existing_inst = client.call("GET", f"{inst_base}/{args.instance}")
    inst_elapsed = 0.0
    if code_get == 200:
        existing_flags = existing_inst.get("databaseFlags", {})
        need_flag = existing_flags.get("google_columnar_engine.enabled") != "on"
        mask = "networkConfig.publicDnsEnabled,networkConfig.authorizedExternalNetworks"
        patch_body: dict[str, Any] = {
            "networkConfig": {
                "publicDnsEnabled": True,
                "authorizedExternalNetworks": [{"cidrRange": caller_cidr}],
            }
        }
        if need_flag:
            mask += ",databaseFlags"
            patch_body["databaseFlags"] = {**existing_flags, "google_columnar_engine.enabled": "on"}
        print(f"==> Instance '{args.instance}' already exists (state={existing_inst.get('state')}); updating CIDR allowlist ({caller_cidr})...")
        t0 = time.perf_counter()
        u_code, u_res = client.call("PATCH", f"{inst_base}/{args.instance}?updateMask={mask}", patch_body)
        if u_code in (200, 201):
            client.wait_operation(u_res["name"], f"Instance '{args.instance}' update")
            inst_elapsed = round(time.perf_counter() - t0, 2)
    else:
        print(f"==> Creating 1-vCPU (4 GB RAM) primary Express instance '{args.instance}' in {chosen_region}...")
        t0 = time.perf_counter()
        i_code, i_res = client.call(
            "POST",
            f"{inst_base}?instanceId={args.instance}",
            {
                "instanceType": "PRIMARY",
                "machineConfig": {"cpuCount": args.cpu_count},
                "networkConfig": {
                    "publicDnsEnabled": True,
                    "authorizedExternalNetworks": [{"cidrRange": caller_cidr}],
                },
                "databaseFlags": {"google_columnar_engine.enabled": "on"},
            },
        )
        if i_code not in (200, 201):
            sys.exit(f"ERROR creating instance (HTTP {i_code}): {json.dumps(i_res, indent=2)}")
        client.wait_operation(i_res["name"], f"Primary instance '{args.instance}'")
        inst_elapsed = round(time.perf_counter() - t0, 2)

    _, inst = client.call("GET", f"{inst_base}/{args.instance}")
    raw_dns = inst.get("networkInfo", {}).get("publicDnsName") or inst.get("publicIpAddress") or ""
    public_dns = raw_dns.rstrip(".")
    db_url = f"postgresql+psycopg://postgres:{password}@{public_dns}:5432/postgres?sslmode=require"

    out_meta = {
        "project": args.project,
        "region": chosen_region,
        "cluster": args.cluster,
        "instance": args.instance,
        "state": inst.get("state"),
        "public_dns": public_dns,
        "caller_ip": caller_ip,
        "cluster_provision_seconds": cluster_elapsed,
        "instance_provision_seconds": inst_elapsed,
        "database_flags": inst.get("databaseFlags", {}),
        "database_url": db_url,
    }
    if args.save_json:
        with open(args.save_json, "w", encoding="utf-8") as fh:
            json.dump(out_meta, fh, indent=2)

    print("\n============================================================================")
    print(f"AlloyDB Express Ready in {chosen_region}! (Cluster: {cluster_elapsed}s, Instance: {inst_elapsed}s)")
    print(f"Public DNS: {public_dns}")
    print("Export ONLY DATABASE_URL below (zero changes to src/ or alembic/):")
    print(f'\nexport DATABASE_URL="{db_url}"\n')
    print("============================================================================")


def cmd_down(args: argparse.Namespace) -> None:
    client = AlloyDBClient(project=args.project, account=args.account)
    region = args.region or "europe-west1"
    print(f"==> Deleting AlloyDB Express cluster '{args.cluster}' in {region} (force=true)...")
    code, res = client.call(
        "DELETE",
        f"projects/{args.project}/locations/{region}/clusters/{args.cluster}?force=true",
    )
    if code == 404:
        print("    Cluster already deleted.")
        return
    if code not in (200, 201):
        sys.exit(f"ERROR deleting cluster (HTTP {code}): {json.dumps(res, indent=2)}")
    client.wait_operation(res["name"], f"Delete cluster '{args.cluster}'")


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage AlloyDB Express via v1beta API")
    sub = parser.add_subparsers(dest="action", required=True)

    p_up = sub.add_parser("up", help="Create or update AlloyDB Express cluster & primary instance")
    p_up.add_argument("--project", required=True)
    p_up.add_argument("--account", default=None)
    p_up.add_argument("--region", default=None, help="Defaults to trying supported Express regions: europe-west2, us-west1")
    p_up.add_argument("--cluster", default="payguard-express")
    p_up.add_argument("--instance", default="payguard-express-primary")
    p_up.add_argument("--cpu-count", type=int, choices=[1, 2], default=1)
    p_up.add_argument("--password", default=None)
    p_up.add_argument("--allow-ip", default=None)
    p_up.add_argument("--save-json", default=None)
    p_up.set_defaults(func=cmd_up)

    p_down = sub.add_parser("down", help="Delete AlloyDB Express cluster cleanly")
    p_down.add_argument("--project", required=True)
    p_down.add_argument("--account", default=None)
    p_down.add_argument("--region", default="europe-west2")
    p_down.add_argument("--cluster", default="payguard-express")
    p_down.set_defaults(func=cmd_down)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
