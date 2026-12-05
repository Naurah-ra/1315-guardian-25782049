import csv
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import yaml
from netmiko import ConnectHandler

PLAYBOOK = "deploy_golden.yaml"
DESIRED_FILE = "desired_state.yaml"
INVENTORY_FILE = "inventory.yaml"


def load_desired():
    with open(DESIRED_FILE, "r") as f:
        return yaml.safe_load(f)


def load_devices():
    with open(INVENTORY_FILE, "r") as f:
        inv = yaml.safe_load(f)

    common_vars = inv.get("all", {}).get("vars", {})
    children = inv.get("all", {}).get("children", {})
    devices = []

    for group_name, group_data in children.items():
        role = "router" if group_name == "routers" else "switch"
        hosts = group_data.get("hosts", {})
        for name, host_vars in hosts.items():
            merged = {**common_vars, **(host_vars or {})}
            devices.append({
                "name": name,
                "role": role,
                "netmiko": {
                    "device_type": "cisco_ios",
                    "host": merged["ansible_host"],
                    "username": merged["ansible_user"],
                    "password": merged["ansible_password"],
                    "secret": merged.get("ansible_become_password", merged["ansible_password"]),
                    "timeout": 10,
                },
            })
    return devices


def check_hostname(conn, dev_name, xyz):
    expected = dev_name if dev_name.endswith(f"-{xyz}") else f"{dev_name}-{xyz}"
    prompt = conn.find_prompt().strip()
    actual = prompt.rstrip("#>")
    if actual == expected:
        return ("GS-01", "hostname", expected, actual, "COMPLIANT")
    return ("GS-01", "hostname", expected, f"renamed to {actual}", "DRIFT")


def check_syslog(conn, syslog_ip):
    expected = f"logging host {syslog_ip}"
    out = conn.send_command("show running-config | include ^logging host")
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    if expected in lines:
        return ("GS-02", "syslog", expected, "present", "COMPLIANT")
    if lines:
        return ("GS-02", "syslog", expected, f"wrong ({lines[0]})", "DRIFT")
    return ("GS-02", "syslog", expected, "missing", "DRIFT")


def check_loopback(conn, lb_cfg):
    lb_name = lb_cfg["name"]
    expected_ip = f"{lb_cfg['ip']}/32"
    expected_desc = lb_cfg["description"]
    expected_str = f"up + {expected_ip} + {expected_desc}"
    out = conn.send_command(f"show running-config interface {lb_name}")
    if "Invalid input" in out or not out.strip():
        return ("GS-03", lb_name, expected_str, "missing", "DRIFT")

    brief = conn.send_command(f"show ip interface brief {lb_name}")
    is_admin_down = "administratively down" in brief.lower() or "\n shutdown" in out.lower()
    has_ip = f"ip address {lb_cfg['ip']} {lb_cfg['mask']}" in out
    has_desc = f"description {expected_desc}" in out

    if not is_admin_down and has_ip and has_desc:
        return ("GS-03", lb_name, expected_str, "OK", "COMPLIANT")

    reasons = []
    if is_admin_down:
        reasons.append("shutdown")
    if not has_ip:
        reasons.append("wrong/missing ip")
    if not has_desc:
        desc_line = [l.strip() for l in out.splitlines() if l.strip().startswith("description ")]
        if desc_line:
            reasons.append(f"renamed to {desc_line[0].replace('description ', '', 1)}")
        else:
            reasons.append("missing description")
    return ("GS-03", lb_name, expected_str, ", ".join(reasons), "DRIFT")


def check_vlan(conn, vlan_cfg):
    vid = str(vlan_cfg["id"])
    vname = vlan_cfg["name"]
    item = f"VLAN {vid}"
    out = conn.send_command(f"show vlan id {vid}")
    if "not found" in out.lower() or "invalid" in out.lower():
        return ("GS-04", item, vname, "missing", "DRIFT")

    actual_name = None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == vid:
            actual_name = parts[1]
            break

    if actual_name == vname:
        return ("GS-04", item, vname, vname, "COMPLIANT")
    if actual_name:
        return ("GS-04", item, vname, f"renamed to {actual_name}", "DRIFT")
    return ("GS-04", item, vname, "missing", "DRIFT")

def poll_device(dev, policy):

    xyz = str(policy["npm_xyz"])
    syslog_ip = str(policy["syslog_server"])
    try:
        with ConnectHandler(**dev["netmiko"]) as conn:
            conn.enable()
            checks = [
                check_hostname(conn, dev["name"], xyz),
                check_syslog(conn, syslog_ip),
            ]
            if dev["role"] == "router":
                checks.append(check_loopback(conn, policy["router_policy"]["loopback"]))
            else:
                checks.append(check_vlan(conn, policy["switch_policy"]["critical_vlan"]))
            return dev["name"], checks, None
    except Exception as e:
        return dev["name"], [], str(e)


def poll_all(devices, policy):
    with ThreadPoolExecutor(max_workers=7) as pool:
        futures = [pool.submit(poll_device, dev, policy) for dev in devices]
        return [f.result() for f in futures]


def ensure_csv_header(csv_path):
    if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
        with open(csv_path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([
                "timestamp", "cycle", "device", "code",
                "item", "expected", "actual", "status", "action"
            ])

def main():

    policy = load_desired()
    devices = load_devices()
    xyz = str(policy["npm_xyz"])
    poll_interval = int(policy["guardian"]["poll_interval"])
    csv_path = f"monitoring_log_{xyz}.csv"
    ensure_csv_header(csv_path)
    dev_names = ", ".join(d["name"] for d in devices)
    print(f"[GUARDIAN-{xyz}] monitoring {dev_names} every {poll_interval}s")
    cycle = 0
    try:
        while True:
            cycle += 1
            t0 = time.time()
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"\n[{now_str}] === cycle {cycle} ===")
            results = poll_all(devices, policy)
            elapsed = time.time() - t0
            with open(csv_path, "a", newline="") as f:
                writer = csv.writer(f)
                for dev_name, checks, err in results:
                    if err:
                        print(f"[UNREACHABLE] {dev_name}: {err}")
                        writer.writerow([
                            now_str, cycle, dev_name, "CONN",
                            "ssh", "reachable", "unreachable", "UNREACHABLE", "NONE"
                        ])
                        continue

                    for code, item, expected, actual, status in checks:
                        tag = "[OK]" if status == "COMPLIANT" else "[DRIFT]"
                        if status == "COMPLIANT":
                            print(f"{tag:7} {dev_name:<8} {code} {item}")
                        else:
                            print(f"{tag:7} {dev_name:<8} {code} {item}: expected {expected}, actual {actual}")
                        writer.writerow([
                            now_str, cycle, dev_name, code,
                            item, expected, actual, status, "NONE"
                        ])

            print(f"polled {len(devices)} devices in {elapsed:.1f}s")
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        print("\n[GUARDIAN] stopped by user.")

if __name__ == "__main__":
    main()
