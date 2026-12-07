---
title: The plugin menu
nav_order: 8
---

# The plugin menu

These are under **Plugins → DahuaEvents**.

| Menu item | What it does |
|---|---|
| **Probe a Camera...** | Asks one camera, by its address, which detections it can send: people, vehicles, tripwire, intrusion and a doorbell button. It needs no device, so it is the quickest check after swapping a camera or updating its firmware. It runs in the background, and the answer goes to the Event Log, with the camera's firmware version. |
| **Test All Cameras** | Checks every device the plugin has, each with its own question (people and vehicles, a tripwire or zone, or a doorbell, on its own NVR channel), and writes a line for each device to the Event Log, the firmware of each camera that answered, then a total such as `Probe complete: 4 capable, 1 no_rule`. It runs in the background, so the menu does not wait for it. |
| **Show Plugin Info** | Writes the plugin's version, details of your Mac and Indigo, where the camera username and password came from, the hold time and the longest detection time to the Event Log. This is useful to include if you ask for help on the Indigo forum. |

**Probe a Camera...** and **Test All Cameras** also write the same details as **Show Plugin Info** first, so one copy from the Event Log has everything needed when asking for help. Neither asks any camera while the username or password is blank: they say so in the Event Log instead.

## Reading the answers

**Test All Cameras** gives each device one line in the Event Log, starting with its name and one of these:

| Starts with | What it means |
|---|---|
| **[OK]** | The device's detection will work: the camera can send it and it is switched on. |
| **[OFF]** | The camera can do it, but it is switched off in the camera's settings. The line says which setting. |
| **[NO RULE]** | A tripwire or intrusion device whose line or zone has not been drawn in the camera's own web interface. |
| **[UNSUPPORTED]** | The camera's firmware cannot send this detection, however it is set up. |
| **[UNREACHABLE]** | The camera did not answer — a wrong address, a wrong username or password, or the camera is off. |

**Probe a Camera...** writes one line with a short answer for every kind of detection, such as `People: yes | Vehicles: yes | Tripwire: no rule drawn`, then a line for each with the camera's reason. A camera that did not answer gets one **[UNREACHABLE]** line instead.
