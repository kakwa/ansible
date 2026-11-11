#!/usr/bin/python
# -*- coding: utf-8 -*-
# detect_screens - report the currently connected display outputs for kanshi.
#
# Returns the ansible_facts.sway_screens fact:
#   {
#     "screens":   [ {"name", "type", "width", "height", "mode"}, ... ],
#     "internal":  "eDP-1" or null,   # name of the internal (laptop) panel
#     "externals": ["DP-1", ...],     # names of all external outputs
#     "source":    "swaymsg" | "wlr-randr" | "sysfs" | "none"
#   }
#
# Detection chain (first one that reports any output wins):
#   1. swaymsg -t get_outputs   (needs a running Wayland compositor)
#   2. wlr-randr                (needs a running WLR compositor)
#   3. /sys/class/drm           (always available; preferred mode only)
#
# The module never fails: if nothing can be read it returns an empty fact
# with source "none" so the play can fall back to sensible defaults.

from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = r'''
---
module: detect_screens
short_description: Detect currently connected display outputs
description:
  - Reports the connected display outputs (name, type, resolution) so a
    kanshi configuration can be generated from the real hardware.
  - Tries C(swaymsg) first, then C(wlr-randr), then C(/sys/class/drm).
  - Never fails; degrades to an empty result if nothing can be read.
options: {}
author:
  - kakwa
'''

EXAMPLES = r'''
- name: Detect connected Sway outputs
  detect_screens
'''

RETURN = r'''
ansible_facts:
  description: Always set.
  contains:
    sway_screens:
      description: Dict with keys C(screens), C(internal), C(externals), C(source).
      type: dict
'''

import json
import os
import re
import subprocess

from ansible.module_utils.basic import AnsibleModule

INTERNAL_PREFIXES = ("EDP", "LVDS", "DSI")

SWAYMSG_TIMEOUT = 5


def classify(name):
    """Classify an output by connector prefix: eDP/LVDS/DSI are internal."""
    prefix = name.split("-", 1)[0].upper()
    return "internal" if prefix in INTERNAL_PREFIXES else "external"


def find_wayland_displays():
    """Candidate WAYLAND_DISPLAY values, inherited value first."""
    candidates = []
    inherited = os.environ.get("WAYLAND_DISPLAY")
    if inherited:
        candidates.append(inherited)

    runtime_dirs = []
    xrd = os.environ.get("XDG_RUNTIME_DIR")
    if xrd:
        runtime_dirs.append(xrd)
    try:
        runtime_dirs.append("/run/user/%d" % os.getuid())
    except (AttributeError, OverflowError):
        pass

    for d in runtime_dirs:
        for i in range(16):
            name = "wayland-%d" % i
            if os.path.exists(os.path.join(d, name)):
                candidates.append(name)

    seen = set()
    unique = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            unique.append(c)
    return unique


def run_cmd(argv, env):
    """Run a command; return stdout text or None on any failure."""
    try:
        p = subprocess.Popen(
            argv,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        out, _err = p.communicate(timeout=SWAYMSG_TIMEOUT)
        if p.returncode != 0:
            return None
        return out.decode("utf-8", "replace")
    except Exception:
        return None


def detect_swaymsg():
    """Try swaymsg -t get_outputs against each candidate display socket."""
    for display in find_wayland_displays():
        env = dict(os.environ)
        env["WAYLAND_DISPLAY"] = display
        out = run_cmd(["swaymsg", "-t", "get_outputs"], env)
        if out is None:
            continue
        try:
            outputs = json.loads(out)
        except ValueError:
            continue
        if not isinstance(outputs, list):
            continue

        screens = []
        for o in outputs:
            name = o.get("name")
            if not name:
                continue
            if not o.get("active", True):
                continue  # disconnected outputs are reported but inactive
            mode = o.get("current_mode") or {}
            width = int(mode.get("width", 0) or 0)
            height = int(mode.get("height", 0) or 0)
            refresh = int(mode.get("refresh", 0) or 0) // 1000
            mode_str = "%dx%d" % (width, height)
            if refresh:
                mode_str += "@%dHz" % refresh
            screens.append({
                "name": name,
                "type": classify(name),
                "width": width,
                "height": height,
                "mode": mode_str,
            })
        if screens:
            return "swaymsg", screens
    return None, None


WLR_MODE_RE = re.compile(r"^\s+(\d+)x(\d+)\+\d+\+\d+\s+\[current\]")


def detect_wlr_randr():
    """Try wlr-randr's default list output."""
    for display in find_wayland_displays():
        env = dict(os.environ)
        env["WAYLAND_DISPLAY"] = display
        out = run_cmd(["wlr-randr"], env)
        if out is None:
            continue

        screens = []
        current_name = None
        for line in out.splitlines():
            if not line.strip():
                continue
            if line[0] in (" ", "\t"):
                if current_name is None:
                    continue
                m = WLR_MODE_RE.match(line)
                if m:
                    screens.append({
                        "name": current_name,
                        "type": classify(current_name),
                        "width": int(m.group(1)),
                        "height": int(m.group(2)),
                        "mode": "%sx%s" % m.group(1, 2),
                    })
            else:
                current_name = line.strip()
        if screens:
            return "wlr-randr", screens
    return None, None


SYSFS_MODE_RE = re.compile(r"^(\d+)x(\d+)")


def detect_sysfs():
    """Read /sys/class/drm: connected status plus preferred mode width."""
    base = "/sys/class/drm"
    try:
        entries = sorted(os.listdir(base))
    except OSError:
        return None, None

    screens = []
    for entry in entries:
        if not re.match(r"^card\d+-", entry):
            continue
        try:
            with open(os.path.join(base, entry, "status")) as f:
                status = f.read().strip()
        except OSError:
            continue
        if status != "connected":
            continue

        width = height = 0
        try:
            with open(os.path.join(base, entry, "modes")) as f:
                first = f.readline().strip()
            m = SYSFS_MODE_RE.match(first)
            if m:
                width = int(m.group(1))
                height = int(m.group(2))
        except OSError:
            pass

        screens.append({
            "name": entry,
            "type": classify(entry),
            "width": width,
            "height": height,
            "mode": "%dx%d" % (width, height) if width else "unknown",
        })
    if screens:
        return "sysfs", screens
    return "none", []


def main():
    module = AnsibleModule(argument_spec={})

    source, screens = detect_swaymsg()
    if source is None:
        source, screens = detect_wlr_randr()
    if source is None:
        source, screens = detect_sysfs()

    internal = None
    externals = []
    for s in screens:
        if s["type"] == "internal" and internal is None:
            internal = s["name"]
        elif s["type"] == "external":
            externals.append(s["name"])

    module.exit_json(changed=False, ansible_facts={
        "sway_screens": {
            "screens": screens,
            "internal": internal,
            "externals": externals,
            "source": source,
        }
    })


if __name__ == "__main__":
    main()
