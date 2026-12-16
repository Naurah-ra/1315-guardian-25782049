from __future__ import annotations
import csv

import os

import re

import subprocess

import time

from concurrent.futures import ThreadPoolExecutor

from datetime import datetime


import yaml

from netmiko import ConnectHandler


PLAYBOOK = "deploy_golden.yaml"

INVENTORY_FILE = "inventory.yaml"

DESIRED_STATE_FILE = "desired_state.yaml"



def load_desired_state(path: str = DESIRED_STATE_FILE) -> dict:

    with open(path, "r", encoding="utf-8") as f:

        return yaml.safe_load(f)



def load_inventory(path: str = INVENTORY_FILE) -> list[dict]:

    with open(path, "r", encoding="utf-8") as f:

        inv = yaml.safe_load(f)


    all_block = inv.get("all", {})

    global_vars = all_block.get("vars", {})

    devices = []


    def add_host(name: str, host_vars: dict, group_name: str = ""):

        merged = {**global_vars, **(host_vars or {})}

        role = "router" if (group_name == "routers" or name.upper().startswith("R")) else "switch"

        netmiko_params = {

            "device_type": "cisco_ios",

            "host": merged.get("ansible_host"),

            "username": merged.get("ansible_user"),

            "password": merged.get("ansible_password"),


        }

        if merged.get("ansible_become_password"):

            netmiko_params["secret"] = merged["ansible_become_password"]


        devices.append({

            "name": name,

            "role": role,

            "netmiko": netmiko_params,

        })


    for host_name, hvars in (all_block.get("hosts") or {}).items():

        add_host(host_name, hvars)


    for grp_name, grp_data in (all_block.get("children") or {}).items():

        grp_vars = (grp_data or {}).get("vars", {})

        for host_name, hvars in ((grp_data or {}).get("hosts") or {}).items():

            add_host(host_name, {**grp_vars, **(hvars or {})}, grp_name)


    return devices



def check_hostname(conn, name: str, xyz: str) -> tuple:

    expected = name if name.endswith(f"-{xyz}") else f"{name}-{xyz}"

    prompt = conn.find_prompt().strip()

    actual_host = prompt.rstrip("#>").strip()

    if actual_host == expected:

        return ("GS-01", "hostname", expected, actual_host, "COMPLIANT")

    return ("GS-01", "hostname", expected, f"renamed to {actual_host}", "DRIFT")



def check_syslog(conn, syslog_server: str) -> tuple:

    expected = f"logging host {syslog_server}"

    out = conn.send_command("show running-config | include logging host")

    pattern = rf"^logging host {re.escape(syslog_server)}\b"

    if re.search(pattern, out, re.MULTILINE):

        return ("GS-02", "syslog", expected, "present", "COMPLIANT")

    return ("GS-02", "syslog", expected, "missing", "DRIFT")



def check_loopback(conn, lb_cfg: dict) -> tuple:

    lb_name = lb_cfg["name"]

    exp_ip = lb_cfg["ip"]

    exp_mask = lb_cfg["mask"]

    exp_desc = lb_cfg["description"]

    expected = f"up + {exp_ip} + {exp_desc}"


    sh_int = conn.send_command(f"show interfaces {lb_name}")

    if "invalid input" in sh_int.lower() or not sh_int.strip():

        return ("GS-03", lb_name, expected, "missing", "DRIFT")

    if "administratively down" in sh_int.lower():

        return ("GS-03", lb_name, expected, "shutdown", "DRIFT")


    sh_run = conn.send_command(f"show running-config interface {lb_name}")

    if f"ip address {exp_ip} {exp_mask}" not in sh_run:

        return ("GS-03", lb_name, expected, "wrong or missing IP", "DRIFT")


    desc_match = re.search(r"^\s*description\s+(.+)$", sh_run, re.MULTILINE)

    if not desc_match:

        return ("GS-03", lb_name, expected, "missing description", "DRIFT")

    if desc_match.group(1).strip() != exp_desc:

        return ("GS-03", lb_name, expected, f"description {desc_match.group(1).strip()}", "DRIFT")


    return ("GS-03", lb_name, expected, "OK", "COMPLIANT")



def check_vlan(conn, vlan_cfg: dict) -> tuple:

    vid = str(vlan_cfg["id"])

    exp_name = vlan_cfg["name"]

    item = f"VLAN {vid}"


    out = conn.send_command(f"show vlan id {vid}")

    if "not found" in out.lower() or "invalid" in out.lower():

        return ("GS-04", item, exp_name, "missing", "DRIFT")


    match = re.search(rf"^{re.escape(vid)}\s+(\S+)\s+", out, re.MULTILINE)

    if not match:

        return ("GS-04", item, exp_name, "missing", "DRIFT")


    actual_name = match.group(1).strip()

    if actual_name != exp_name:

        return ("GS-04", item, exp_name, f"renamed to {actual_name}", "DRIFT")


    return ("GS-04", item, exp_name, exp_name, "COMPLIANT")



def poll_device(dev: dict, policy: dict) -> dict:

    name = dev["name"]

    xyz = str(policy["npm_xyz"])

    try:

        with ConnectHandler(**dev["netmiko"]) as conn:

            if dev["netmiko"].get("secret"):

                conn.enable()

            checks = [

                check_hostname(conn, name, xyz),

                check_syslog(conn, str(policy["syslog_server"])),

            ]

            if dev["role"] == "router":

                checks.append(check_loopback(conn, policy["router_policy"]["loopback"]))

            else:

                checks.append(check_vlan(conn, policy["switch_policy"]["critical_vlan"]))

        return {"device": name, "reachable": True, "checks": checks, "error": None}

    except Exception as exc:

        return {"device": name, "reachable": False, "checks": [], "error": str(exc).splitlines()[0]}



def poll_all(devices: list[dict], policy: dict, max_workers: int = 7) -> list[dict]:

    with ThreadPoolExecutor(max_workers=max_workers) as pool:

        return list(pool.map(lambda d: poll_device(d, policy), devices))



def run_ansible(hosts: list[str]) -> tuple[int, str]:

    limit_str = ",".join(sorted(hosts))

    cmd = [

        "ansible-playbook",

        "-i",

        INVENTORY_FILE,

        PLAYBOOK,

        "--limit",

        limit_str,

    ]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)

    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")

    if "PLAY RECAP" in combined:

        recap = "PLAY RECAP" + combined.split("PLAY RECAP")[-1].strip()

    else:

        recap = combined.strip()[-400:]

    return proc.returncode, recap



def append_report(report_path: str, text: str) -> None:

    with open(report_path, "a", encoding="utf-8") as f:

        f.write(text)



def main() -> None:

    policy = load_desired_state()

    devices = load_inventory()


    xyz = str(policy["npm_xyz"])

    poll_interval = int(policy["guardian"]["poll_interval"])

    max_heal_attempts = int(policy["guardian"]["max_heal_attempts"])


    csv_path = f"monitoring_log_{xyz}.csv"

    report_path = f"incident_report_{xyz}.md"


    if not os.path.exists(csv_path):

        with open(csv_path, "w", newline="", encoding="utf-8") as f:

            writer = csv.writer(f)

            writer.writerow([

                "timestamp", "cycle", "device", "code", "item",

                "expected", "actual", "status", "action"

            ])


    dev_names = ", ".join(d["name"] for d in devices)

    print(f"[GUARDIAN-{xyz}] monitoring {dev_names} every {poll_interval}s")


    cycle = 0

    incident_open = False

    incident_id = 0

    incident_start_epoch = 0.0

    attempts = 0

    escalated = False

    drifted_keys: set[tuple[str, str]] = set()


    try:

        while True:

            cycle += 1

            t0 = time.time()

            now_dt = datetime.now()

            ts = now_dt.strftime("%Y-%m-%d %H:%M:%S")

            print(f"\n[{ts}] === cycle {cycle} ===")


            results = poll_all(devices, policy, max_workers=len(devices))

            elapsed = time.time() - t0


            drift_items = []

            unreachable_devices = []


            for res in results:

                dev = res["device"]

                if not res["reachable"]:

                    unreachable_devices.append(dev)

                    print(f"[UNREACHABLE] {dev:<8} {res['error']}")

                    continue


                for code, item, expected, actual, status in res["checks"]:

                    if status == "COMPLIANT":

                        print(f"[OK]          {dev:<8} {code} {item}")

                    else:

                        print(f"[DRIFT]       {dev:<8} {code} {item}: expected {expected}, actual {actual}")

                        drift_items.append((dev, code, item, expected, actual))


            print(f"polled {len(devices)} devices in {elapsed:.1f}s")


            drift_action = "NONE"

            verified_recovered = False


            if drift_items:

                drifted_hosts = sorted({d[0] for d in drift_items})


                if not incident_open:

                    incident_open = True

                    incident_id += 1

                    incident_start_epoch = time.time()

                    attempts = 0

                    escalated = False

                    drifted_keys = set()


                    table_lines = [

                        f"\n## Incident #{incident_id} detected {ts}\n",

                        "| Device | Code | Item | Actual |\n",

                        "| --- | --- | --- | --- |\n",

                    ]

                    for dev, code, item, _, actual in drift_items:

                        table_lines.append(f"| {dev} | {code} | {item} | {actual} |\n")

                    append_report(report_path, "".join(table_lines))


                for dev, code, _, _, _ in drift_items:

                    drifted_keys.add((dev, code))


                if attempts < max_heal_attempts:

                    attempts += 1

                    limit_str = ",".join(drifted_hosts)

                    print(f"[AUTO-HEAL] attempt {attempts}/{max_heal_attempts}: {PLAYBOOK} --limit {limit_str}")

                    rc, recap = run_ansible(drifted_hosts)

                    print(recap)

                    drift_action = "TRIGGER_ANSIBLE"


                    append_report(

                        report_path,

                        f"\n### Remediation attempt {attempts}\n"

                        f"`--limit {limit_str}` exit {rc}\n\n"

                        f"```text\n{recap}\n```\n"

                    )

                else:

                    print("[ESCALATE] auto-heal limit reached, waiting for a human")

                    drift_action = "ESCALATE_HUMAN"

                    if not escalated:

                        escalated = True

                        append_report(

                            report_path,

                            f"\n### Escalation ({ts})\n"

                            f"Still drifting after {max_heal_attempts} remediation attempts.\n"

                        )


            elif incident_open and not unreachable_devices:

                ttr = max(1, round(time.time() - incident_start_epoch))

                hms = now_dt.strftime("%H:%M:%S")

                print(f"[RECOVERED] incident #{incident_id} closed, time to recover {ttr}s")

                append_report(

                    report_path,

                    f"\n### Verified recovered ({hms})\n"

                    f"Time to recover: {ttr} s after {attempts} attempt(s).\n"

                )

                verified_recovered = True

                incident_open = False


            with open(csv_path, "a", newline="", encoding="utf-8") as f:

                writer = csv.writer(f)

                for res in results:

                    dev = res["device"]

                    if not res["reachable"]:

                        writer.writerow([

                            ts, cycle, dev, "CONN", "ssh",

                            "reachable", res["error"], "UNREACHABLE", "NONE"

                        ])

                        continue


                    for code, item, expected, actual, status in res["checks"]:

                        if status == "DRIFT":

                            row_action = drift_action

                        elif verified_recovered and (dev, code) in drifted_keys:

                            row_action = "VERIFIED_RECOVERED"

                        else:

                            row_action = "NONE"


                        writer.writerow([

                            ts, cycle, dev, code, item,

                            expected, actual, status, row_action

                        ])


            if verified_recovered:

                drifted_keys = set()


            time.sleep(poll_interval)

    except KeyboardInterrupt:

        print("\n[GUARDIAN] stopped by user.")



if __name__ == "__main__":

    main()
