---
title: Version history
nav_order: 10
---

# Version history

The newest version is at the top.

## 1.26.3 — 7 December 2026

Two fixes from the check made on 1.26.2.

**Saving the camera dialog unchanged leaves each device's own address and channel alone.** 1.26.2 passed the dialog's address and channel to every device of the camera whenever a device's own value differed. If you had changed one device in its own settings, saving the camera dialog without touching anything moved the others to the first device's values. Now the address and channel are passed on only when you change them in the dialog, as the hold already was.

**A device whose check could not tell is asked again once per connection, as the notes said.** In 1.26.2 it was asked once each time the plugin started a camera's connection worker, so after the stream dropped and came back it was never asked again until a restart. Now each drop lets the next connection ask once more. The five-minute "still connected" messages of one connection still never ask again.

## 1.26.2 — 7 December 2026

The second round of fixes from the same review. It also carries everything listed under 1.26.1, which was held back for one fault and never released on its own.

**A device whose check could not tell is asked again once, not every five minutes.** 1.26.1 checked such a device again when the camera's connection came up, which was right, but it did so again every time the plugin marked the connection as heard from, every five minutes. A device whose check kept failing while the camera was otherwise connected wrote an error to the Event Log every five minutes and flipped between **Connected** and **Reconnecting**. Now it is asked again once each time the plugin opens a new connection to the camera, and otherwise left alone until you choose **Send Status Request**.

**A camera that keeps dropping is one outage.** A camera that connected and dropped again straight away wrote a warning and a "back" line every time. Now the outage only ends once the connection has stayed up and carried data for 20 seconds, so it is one warning, the hourly reminder and one line when it is really back. A camera that takes the connection and then sends nothing also waits longer between tries, as any failing camera does, rather than being asked every 21 seconds.

**Test All Cameras asks each device its own question.** It used to ask every camera only about people and vehicles on its first channel, so a working doorbell or tripwire was reported as **[UNSUPPORTED]**. Now each device is checked the way the plugin checks it at start, with one line per device, and each camera is asked for its firmware once, and only if it answered. **Probe a Camera...** now reports every kind of detection, runs in the background so the menu cannot time out, and skips the firmware question for a camera that did not answer.

**No blank login from the menu either.** **Test All Cameras**, **Probe a Camera...** and **Check This Camera** now say plainly that the username or password is missing, rather than asking a camera with an empty login.

**The camera dialog shows what the camera already has.** Opened again for a camera, it now ticks that camera's own detections and shows its hold. Before, People and Vehicles were always ticked, so reopening a doorbell's dialog and closing it could make Person and Vehicle devices nobody wanted. A new address, channel or hold typed there now reaches the camera's existing devices, where it used to be quietly ignored. Unticking a detection still keeps its device, and the Event Log now says so.

**Smaller fixes.** A hold override that is not a whole number of seconds is refused when you save, in both the camera dialog and a device's own settings, rather than being replaced by the plugin's hold with a warning at every start. **Detections today** is set back to 0 when a device starts on a later day than its last detection, so a plugin that was stopped over midnight no longer shows yesterday's count all day. Replacing or stopping a camera's connection no longer holds up Indigo while it closes, and a connection can no longer be left open for a camera whose last device has just stopped. A letter split across two pieces of the camera's message is no longer garbled.

## 1.26.1 — 7 December 2026

Held back for one fault and never released on its own: 1.26.2 carries all of it.

A round of fixes from a full review of the plugin, most of them about what happens when a camera drops out or something odd comes back from it.

**A camera that drops out is back within a second or two.** Each failed try doubles the wait before the next, up to a minute, which is right while a camera is away. But the wait never went back down, so once a camera had been away for a few minutes, every later blip, even weeks later, cost a minute of missed detections before the plugin tried again. Now the wait starts again from one second after a connection that was working properly. The waits also vary a little, so cameras that drop together no longer all try again at the same instant.

**One warning per outage.** A camera that was away used to put a warning in the Event Log at every failed try, about one a minute for as long as it was gone. Now there is one warning when the connection is lost, saying why in plain words, a reminder each hour it stays down with the number of tries, and one line when it is back. The device still shows **Reconnecting** the whole time.

**A camera's connection can no longer stop for good without anyone knowing.** An unusual reply from the camera at the moment its connection started could end the part of the plugin that listens to that camera, with its devices left showing **Connected** and nothing behind them. Now that cannot end it, anything else unexpected is reported, and the plugin starts a new listener, no more than once a minute, unless the camera has already said it cannot send anything its devices need.

**No login is sent without a username and password.** With nothing filled in, the plugin used to send every camera an empty login every half hour, which the camera refused and which might count towards locking its account, and then the devices blamed the camera. Now nothing is sent until the details are filled in, and the devices say **no camera username or password set**.

**Only a real refusal counts as one.** A camera that asked for a login the plugin could not even answer, for instance because it wanted HTTPS, was recorded as having refused the password and left alone for 30 minutes. No password was sent, so it cannot count towards a lock. Now it is reported as what it is, and the plugin keeps trying as for any other fault.

**Smaller fixes.** A doorbell whose type could not be read for a moment is now "could not tell" rather than "not a doorbell", which left it in red until someone checked it by hand. A device whose check could not tell, because the camera was away when the device started, is checked again once the camera's connection comes up, so a camera with smart detection switched off no longer shows healthy. **Send Status Request** on a device that never started, such as a duplicate, leaves it in error and says why, rather than showing it **Connected**. A device that is disabled, or a plugin stopped, in the middle of a detection now switches off. One failed state change no longer loses the detections queued behind it, and a device that failed to switch off is tried again. An old check that finished late, after a newer one or after the device stopped, no longer overwrites the newer answer, and a listener being replaced can no longer show the camera's devices as **Connected** or undo a refused login of new details.

## 1.26 — 1 December 2026

**Camera refused the login now shows.** Indigo keeps its own copy of each device's list of states, taken when the device was made, and does not look at the plugin's list again. So a device made before 1.22 could not show **Camera refused the login**, and one made before 1.20 could not show **No rule drawn on the camera**: Indigo refused the change and logged an error instead. Every device in this house was affected. Now each device asks Indigo to read the plugin's list again when it starts, so every status the plugin knows can be shown.

## 1.25 — 1 November 2026

**Detections passed on as soon as they arrive.** The plugin waits for the camera's connection to have something new, then reads it. But the part of Python that reads the connection takes in more than it is asked for and keeps the rest aside, and the plugin's wait could not see that. So a message could sit there, already received, until the camera next sent anything, which is its "still here" message every five seconds. It happened when a long message, or two messages close together, arrived at once, and more often with cameras that send their stream in pieces of a stated size (called chunked). It affected a detection starting as much as one stopping, so a device could switch on late, or stay on longer than it should. Now the plugin looks in that store first, every time. It made no difference to how fast the plugin stops.

## 1.24 — 1 November 2026

**Detections reported as a single moment.** A camera normally says when a detection starts and again when it stops. Some events can instead arrive as one message, called a pulse, meaning it happened and is already over. The plugin treated anything that was not a start as a stop, so a pulse never switched its device on, and nothing said why. Now a pulse switches the device on, it holds for the usual time, and then switches off, just like a short detection, and it counts in **Detections today**. A message of any other kind the plugin does not know is now ignored rather than read as a stop, with one warning in the Event Log naming it, so it can be reported.

## 1.23 — 1 November 2026

**Cameras on an NVR.** An NVR sends the detections for all its cameras on one connection, and says which channel each one came from. The plugin ignored that, so a device pointed at an NVR switched on for a person on any channel, and a detection ending on one channel could start switching it off while another channel was still seeing someone. Its checks also only ever looked at the first channel's settings. Now a device has an **NVR channel** setting. Fill it in and the device hears only that channel, and **Check This Camera** and **Send Status Request** look at that channel's settings and drawn rules. Leave it blank, as for an ordinary camera, and the device hears every channel as before, but stays on until every channel that started a detection has finished. Two devices that would hear the same detections, such as one for channel 2 and one for every channel, are refused when you save the second.

## 1.22 — 1 November 2026

**A wrong password no longer locks the camera's account.** When the camera turned down the username or password, the plugin quietly tried the same password five more times, then treated it like a dropped connection and did it all again every minute. Dahua cameras lock an account after a few failed logins, so a password changed on the camera but not in Indigo kept that account locked, including for an NVR or phone app using it. Now each login sends the password once, and a refusal is remembered for that camera: nothing else asks it with the same details for 30 minutes, so a plugin start, which checks every device at the same moment, costs the camera one failed login in all. Until a camera has accepted the details, the plugin asks it one thing at a time, so the first refusal stops the rest. When the camera refuses it, the camera's devices show **Camera refused the login** in red, the Event Log says so, and the plugin waits 30 minutes before trying again, in case the camera has only locked the account for a while. Saving new details in **Configure** reconnects at once.

## 1.21 — 5 October 2026

**A device no longer gets stuck on.** The camera says when a detection starts and again when it stops. If the second message never arrived, because the camera rebooted or its connection dropped in between, the device stayed on until the next detection of the same kind, which on a quiet camera could be hours. Now, when a camera's connection drops or is replaced, any of its devices that are on switch off after the usual hold, unless the camera reports something new in the meantime.

**Longest detection.** A new setting in **Configure**, 10 minutes to start with, switches off a device that has heard nothing from the camera for that long since its last detection, and writes a line in the Event Log saying no stop arrived. Set it to 0 for no limit.

**One device per camera and detection.** Two devices watching the same camera for the same thing used to share one connection quietly, so only one of them ever switched, and deleting either could leave the other deaf. A second one is now refused when you save it, with a message naming the device that already does the job, and one made before this version is shown in error instead of taking over.

## 1.20 — 27 September 2026

**A red message now stays until the problem is fixed.** When a detection cannot work, for instance because no tripwire is drawn on the camera, the device shows a short red message saying why. Indigo wipes that message whenever a plugin updates anything else on the device, and this plugin updates its devices every night at midnight, when the count of detections goes back to 0, and whenever the camera's connection drops. So the message quietly disappeared and the device looked healthy, including to any plugin that watches for devices in trouble. Now the message only goes when the plugin sees the problem is gone: the camera checks out when you choose **Send Status Request**, the connection comes back for a device that can work, or the device restarts.

**Reconnecting only while the camera is really away.** A device that cannot work showed **Reconnecting** when the camera's connection dropped, and then stayed on it after the connection came back, until you chose **Send Status Request**. It now goes back to what it said before, such as **No rule drawn on the camera**, as soon as the camera is back.

## 1.19.1 — 27 September 2026

Since 1.18 the plugin swaps a camera's connection while it runs, when a second device on the camera needs something the first did not. The old connection's last word, "stopped", was being written to every device on that camera, and Indigo refused it and logged an error for each one. It is now ignored, and the new connection reports for itself.

## 1.19 — 27 September 2026

**Settings take effect when you click Save.** Changing the hold, the camera username or the camera password in **Configure** used to do nothing until the plugin was reloaded. Now a new hold reaches every device straight away, apart from any device with its own hold, which keeps it. A change to a device's own hold, in that device's settings, also works as soon as you click Save. A new username or password reconnects every camera with it and checks each device again, so a camera that turned the old login away comes right without a reload. The shared `IndigoSecrets.py` file still needs a reload after a change, because the plugin reads it only when it starts.

**A template for the shared file.** The plugin now comes with `IndigoSecrets_example.py`, holding the two lines it reads with empty values, ready to copy and fill in. The Settings page says where to find it.

## 1.18 — 27 September 2026

**Vehicle devices now switch on.** On a camera with both a Person and a Vehicle device, the plugin opened the camera's connection when the first device started and asked only for that device's detection. The second device joined the same connection without its detection being added, so it never switched on. On the house this was written for, the Drive camera's Person device switched over a thousand times in September and its Vehicle device not once. The plugin now reopens the connection whenever a device needs a detection it is not asking for, so every device on a camera works, and a device added later works without a restart. Show Plugin Info now says how many cameras are in use, in place of an old line about the plugin's early stages.

## 1.17 — 22 September 2026

**Doorbells.** A Dahua or Amcrest video doorbell can have a **Pressed** device, which switches on when somebody presses the button and off again once the hold runs out, so a press can run a trigger like any other detection. Tick **Doorbell button** when you add the doorbell, or choose **Doorbell button pressed** in an existing device's settings. The button reports itself as an unanswered call, and at least the Amcrest AD110 sends that without listing it among the events it offers, so the plugin also goes by the doorbell's model name. An ordinary camera given a doorbell device says it is not a doorbell.

## 1.16 — 11 September 2026

The plugin carries a note of where its code lives on GitHub, the same way other Indigo plugins do. Nothing else changed.

## 1.15 — 6 September 2026

A tripwire or intrusion rule that is drawn but switched off at the camera now shows **switched off at the camera**. Before, it showed **no rule drawn on the camera**, as if it had never been drawn.

## 1.14 — 6 September 2026

A tripwire or intrusion zone that was drawn and switched on could still show **no rule drawn on the camera**. Cameras record which kind of rule each one is in one of two places, depending on their firmware, and the plugin only looked in the first. It now looks in both.

## 1.13 — 6 September 2026

A device that could never work — no rule drawn, switched off, or not supported — went back to showing **Connected** whenever the camera's connection came back, because the devices on one camera share it. Each device now keeps its own answer until **Send Status Request** or a restart checks again.

## 1.12 — 6 September 2026

- A camera name or hold containing `&`, `<`, `>`, `"` or `'` stopped the devices being created. Those characters now become question marks.
- A Tripwire or Intrusion device with no rule drawn could not show that, because Indigo refused the value. It now shows **No rule drawn on the camera**.

## 1.11 — 6 September 2026

Each detection now goes to the plugin's own log file rather than the Indigo Event Log, which it had been filling with about fifty lines a day. The devices change exactly as before, and a new setting, **Log detections to the Indigo event log**, puts the lines back. Problems with a camera's connection still go to the Event Log.

## 1.10 — 3 September 2026

A camera with nothing to report for hours no longer looks as if it has stopped. The plugin now marks its devices as heard from every five minutes while the connection stays open, so anything that watches for silent devices can tell a quiet camera from a lost one. A connection that really has gone quiet is still caught as quickly as before.

## 1.9 — 1 September 2026

Adding a camera failed with a message about an illegal character, because of a symbol in the summary 1.8 added. Everything the plugin writes to Indigo is now plain letters, numbers and punctuation.

## 1.8 — 1 September 2026

The camera dialog has a **Check This Camera** button, which asks the camera what it can do and ticks the detections that will work.

## 1.7 — 1 September 2026

- **Send Status Request** checks the camera again, and **Turn On** and **Turn Off** say the device is read-only. Before, Indigo dropped them with an error.
- **Detections today** goes back to 0 at midnight. Before, it only reset at the next detection, so it showed yesterday's count all morning.

## 1.6 — 1 September 2026

- **Tripwires and intrusion zones**, for older cameras without smart motion detection.
- The plugin checks that a rule is actually drawn and switched on, and says so plainly when it is not.
- The camera dialog asks which detections you want, so you only get the devices you use.

## 1.5 — 1 September 2026

The plugin stops in under a second when Indigo restarts it or you install a new version. With five cameras it used to take about 26 seconds, long enough for Indigo to force it to quit.

## 1.4 — 1 September 2026

A first fix for the plugin having to be forced to quit when Indigo restarted it or a new version was installed. Version 1.5 finished the job.

## 1.3 — 1 September 2026

A camera sending detections faster than the plugin could handle them could have left every device switched on, including those on other cameras. The plugin now handles a limited number at a time, so the others carry on as normal.

## 1.2 — 1 September 2026

Every log line starts with the time to the thousandth of a second, the same as my other plugins.

## 1.1 — 1 September 2026

- **Live detections.** Devices switch on and off as the cameras report people and vehicles.
- One dialog per camera creates its Person and Vehicle devices together.
- The **hold**, set for every camera or for one, so one person walking past runs a trigger once.
- **Test All Cameras** runs in the background, so a slow camera cannot leave the menu waiting.

## 1.0 — 1 September 2026

The first version. It checks whether a camera can really send people and vehicle detections from the list of events the camera offers, rather than trusting its settings, and adds **Probe a Camera...** and **Test All Cameras** to the Plugins menu.
