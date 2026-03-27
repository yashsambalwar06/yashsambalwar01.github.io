"""
Android Backup, Extraction & Analysis Tool
Backend: Python + Flask
Requirements: pip install flask
ADB must be installed on your system: https://developer.android.com/tools/adb
"""

import subprocess
import os
import json
import csv
import re
from datetime import datetime
from flask import Flask, jsonify, request, send_from_directory

app = Flask(__name__, static_folder=".")

BACKUP_DIR = "backups"
os.makedirs(BACKUP_DIR, exist_ok=True)


# ─────────────────────────────────────────────
# ADB HELPERS
# ─────────────────────────────────────────────

def run_adb(args: list[str]) -> tuple[str, str, int]:
    """Run an ADB command and return (stdout, stderr, returncode)."""
    try:
        result = subprocess.run(
            ["adb"] + args,
            capture_output=True, text=True, timeout=30
        )
        return result.stdout.strip(), result.stderr.strip(), result.returncode
    except FileNotFoundError:
        return "", "ADB not found. Please install Android Debug Bridge.", 1
    except subprocess.TimeoutExpired:
        return "", "ADB command timed out.", 1


def adb_shell(cmd: str) -> tuple[str, str, int]:
    return run_adb(["shell", cmd])


# ─────────────────────────────────────────────
# API ROUTES
# ─────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory(".", "index.html")


# --- Device Info ---

@app.route("/api/device/status")
def device_status():
    out, err, code = run_adb(["devices"])
    if code != 0:
        return jsonify({"connected": False, "error": err})

    lines = [l for l in out.splitlines() if "\t" in l]
    if not lines:
        return jsonify({"connected": False, "devices": []})

    devices = [{"serial": l.split("\t")[0], "state": l.split("\t")[1]} for l in lines]
    return jsonify({"connected": True, "devices": devices})


@app.route("/api/device/info")
def device_info():
    fields = {
        "manufacturer": "ro.product.manufacturer",
        "model":        "ro.product.model",
        "android":      "ro.build.version.release",
        "sdk":          "ro.build.version.sdk",
        "serial":       "ro.serialno",
    }
    info = {}
    for key, prop in fields.items():
        out, _, _ = adb_shell(f"getprop {prop}")
        info[key] = out or "Unknown"

    # Battery level
    bat, _, _ = adb_shell("dumpsys battery | grep level")
    m = re.search(r"level:\s*(\d+)", bat)
    info["battery"] = int(m.group(1)) if m else "Unknown"

    # Storage
    storage, _, _ = adb_shell("df /sdcard | tail -1")
    info["storage_raw"] = storage

    return jsonify(info)


# --- Backup ---

@app.route("/api/backup/files", methods=["POST"])
def backup_files():
    """Pull common folders from the device to local backup directory."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = os.path.join(BACKUP_DIR, timestamp)
    os.makedirs(backup_path, exist_ok=True)

    folders = request.json.get("folders", ["/sdcard/DCIM", "/sdcard/Download"])
    results = []

    for folder in folders:
        name = folder.replace("/", "_").strip("_")
        dest = os.path.join(backup_path, name)
        out, err, code = run_adb(["pull", folder, dest])
        results.append({
            "folder": folder,
            "success": code == 0,
            "message": out or err,
            "dest": dest,
        })

    return jsonify({"timestamp": timestamp, "backup_path": backup_path, "results": results})


# --- Extract ---

@app.route("/api/extract/contacts")
def extract_contacts():
    """Export contacts from the device (requires content provider access)."""
    out, err, code = adb_shell(
        "content query --uri content://com.android.contacts/data "
        "--projection display_name:data1 "
        "--where 'mimetype=\"vnd.android.cursor.item/phone_v2\"'"
    )
    if code != 0:
        return jsonify({"success": False, "error": err})

    contacts = []
    for line in out.splitlines():
        m = re.search(r"display_name=([^,]+).*?data1=([^,\)]+)", line)
        if m:
            contacts.append({"name": m.group(1).strip(), "phone": m.group(2).strip()})

    # Save to JSON
    path = os.path.join(BACKUP_DIR, "contacts.json")
    with open(path, "w") as f:
        json.dump(contacts, f, indent=2)

    return jsonify({"success": True, "count": len(contacts), "contacts": contacts[:50]})


@app.route("/api/extract/sms")
def extract_sms():
    """Extract SMS messages."""
    out, err, code = adb_shell(
        "content query --uri content://sms "
        "--projection address:body:date:type"
    )
    if code != 0:
        return jsonify({"success": False, "error": err})

    messages = []
    for line in out.splitlines():
        addr = re.search(r"address=([^,]+)", line)
        body = re.search(r"body=([^,]+(?:,[^=]+)*?)(?:, \w+=|$)", line)
        date = re.search(r"date=(\d+)", line)
        typ  = re.search(r"type=(\d+)", line)
        if addr and body:
            ts = int(date.group(1)) // 1000 if date else 0
            messages.append({
                "address": addr.group(1).strip(),
                "body": body.group(1).strip()[:200],
                "date": datetime.fromtimestamp(ts).isoformat() if ts else "",
                "type": "sent" if typ and typ.group(1) == "2" else "received",
            })

    path = os.path.join(BACKUP_DIR, "sms.json")
    with open(path, "w") as f:
        json.dump(messages, f, indent=2)

    return jsonify({"success": True, "count": len(messages), "messages": messages[:50]})


@app.route("/api/extract/apps")
def extract_apps():
    """List installed apps (user apps only)."""
    out, err, code = adb_shell("pm list packages -3 -f")
    if code != 0:
        return jsonify({"success": False, "error": err})

    apps = []
    for line in out.splitlines():
        m = re.match(r"package:(.+?)=(.+)", line)
        if m:
            apps.append({"apk_path": m.group(1), "package": m.group(2)})

    path = os.path.join(BACKUP_DIR, "apps.json")
    with open(path, "w") as f:
        json.dump(apps, f, indent=2)

    return jsonify({"success": True, "count": len(apps), "apps": apps})


# --- Analyse ---

@app.route("/api/analyse/summary")
def analyse_summary():
    """Read saved extracts and produce a summary report."""
    report = {}

    # Contacts
    cpath = os.path.join(BACKUP_DIR, "contacts.json")
    if os.path.exists(cpath):
        with open(cpath) as f:
            contacts = json.load(f)
        report["contacts"] = {"total": len(contacts)}

    # SMS
    spath = os.path.join(BACKUP_DIR, "sms.json")
    if os.path.exists(spath):
        with open(spath) as f:
            msgs = json.load(f)
        sent     = sum(1 for m in msgs if m.get("type") == "sent")
        received = sum(1 for m in msgs if m.get("type") == "received")
        # top senders
        from collections import Counter
        senders = Counter(m["address"] for m in msgs if m.get("type") == "received")
        report["sms"] = {
            "total": len(msgs),
            "sent": sent,
            "received": received,
            "top_senders": senders.most_common(5),
        }

    # Apps
    apath = os.path.join(BACKUP_DIR, "apps.json")
    if os.path.exists(apath):
        with open(apath) as f:
            apps = json.load(f)
        report["apps"] = {"total": len(apps), "sample": [a["package"] for a in apps[:10]]}

    # Backups
    backups = [d for d in os.listdir(BACKUP_DIR) if os.path.isdir(os.path.join(BACKUP_DIR, d))]
    report["backups"] = {"count": len(backups), "folders": sorted(backups)}

    return jsonify(report)


if __name__ == "__main__":
    print("Starting Android Tool server at http://localhost:5000")
    app.run(debug=True, port=5000)
