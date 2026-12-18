"""Run the summary job as a per-user Windows Task Scheduler task."""
import csv
from datetime import date
import os
from pathlib import Path
import subprocess
import tempfile
from xml.etree import ElementTree as ET

from shared import STATE


def task_identity():
    result = subprocess.run(["whoami.exe", "/user", "/fo", "csv", "/nh"],
                            check=True, capture_output=True, text=True, errors="replace")
    _, sid = next(csv.reader(result.stdout.splitlines()))
    return f"Ronak Obsidian Memory ({sid})", sid


def task_xml(sid, python, script, at, today):
    task = ET.Element("Task", {"version": "1.2", "xmlns": "http://schemas.microsoft.com/windows/2004/02/mit/task"})
    registration = ET.SubElement(task, "RegistrationInfo")
    ET.SubElement(registration, "Description").text = "Summarize local Obsidian Memory notes."
    triggers = ET.SubElement(task, "Triggers")
    daily = ET.SubElement(triggers, "CalendarTrigger")
    repetition = ET.SubElement(daily, "Repetition")
    ET.SubElement(repetition, "Interval").text = "PT1H"
    ET.SubElement(repetition, "Duration").text = "P1D"
    ET.SubElement(daily, "StartBoundary").text = f"{today}T{at}:00"
    ET.SubElement(ET.SubElement(daily, "ScheduleByDay"), "DaysInterval").text = "1"
    ET.SubElement(ET.SubElement(triggers, "LogonTrigger"), "UserId").text = sid
    ET.SubElement(triggers, "RegistrationTrigger")

    principal = ET.SubElement(ET.SubElement(task, "Principals"), "Principal", {"id": "User"})
    ET.SubElement(principal, "UserId").text = sid
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, "RunLevel").text = "LeastPrivilege"
    settings = ET.SubElement(task, "Settings")
    ET.SubElement(settings, "MultipleInstancesPolicy").text = "IgnoreNew"
    ET.SubElement(settings, "DisallowStartIfOnBatteries").text = "false"
    ET.SubElement(settings, "StopIfGoingOnBatteries").text = "false"
    ET.SubElement(settings, "StartWhenAvailable").text = "true"

    action = ET.SubElement(ET.SubElement(task, "Actions", {"Context": "User"}), "Exec")
    ET.SubElement(action, "Command").text = str(python)
    ET.SubElement(action, "Arguments").text = subprocess.list2cmdline([str(script), "scheduled", "--task"])
    ET.SubElement(action, "WorkingDirectory").text = str(script.parent)
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def schtasks(action, task, *args, check=False):
    return subprocess.run(["schtasks.exe", action, "/TN", task, *args], check=check,
                          capture_output=not check, creationflags=subprocess.CREATE_NO_WINDOW)


def install(python, script, at):
    task, sid = task_identity()
    python = Path(python)
    pythonw = python.with_name("pythonw.exe")
    STATE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=STATE) as temporary:
        path = Path(temporary) / "summary-task.xml"
        path.write_bytes(task_xml(sid, pythonw if pythonw.is_file() else python, script, at, date.today()))
        schtasks("/Create", task, "/XML", str(path), "/F", check=True)


def loaded():
    task, _ = task_identity()
    return schtasks("/Query", task).returncode == 0


def remove():
    task, _ = task_identity()
    if schtasks("/Query", task).returncode == 0:
        schtasks("/Delete", task, "/F", check=True)
