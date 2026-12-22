# DL Sentinel — How To Use
> **Private site data.** Keep real settings, schedules, logs, tutoring data and
> device snapshots in restricted storage. Any references below to keeping or
> committing these files mean a separate private site repository. The source
> tree and default packages contain examples only. Use --site-dir only for
> private Windows builds.


Short instructions for each feature. Start at `http://<server>:8090`; every
page has the same tabs across the top.

**Main pages for administrators**

| Page | What it's for |
| --- | --- |
| `/` (Dashboard) | Fleet health right now, plus ad-hoc calls |
| `/board` (Class Board) | What is on air this minute, and fixing it |
| `/schedule` | Entering classes, holidays, and term imports |
| `/configs` | Saved codec settings and differences from the baseline (§6a) |
| `/reports` | Numbers for any date range |
| `/room/<name>` | One room, end to end: what is wrong with it and whether today is unusual |
| `/tutoring` | Zoom tutoring sessions: did each start on time, and how many joined (§5b) |

**The tab bar.** Every page has the same bar at the top: the tabs in the same
order on the left, the one you are on lit and underlined (a room page lights
Dashboard and adds a *Dashboard › room* line under the bar). The right end
shows how old the page's data is (amber when stale, red when contact is
lost), the time, the account you are signed in as, and **Log out**. A tab
carries a small badge only when its area has something to say, refreshed
every 15 seconds on every page:

| Badge | On | Means |
| --- | --- | --- |
| `✖ 3` red, `◐ 3` amber, `3` grey | Dashboard | Open alerts, coloured by the worst (critical, warning, info only) |
| `2 live` blue, `◐ 2 live` amber | Class Board | Classes on air; amber when one has a room not connected |
| `1 live` blue | Tutoring | Tutoring sessions in their meeting now |

No badge means nothing to report. If the badges go grey, the last refresh
failed and they show the last counts known. Hover a badge for the detail.

**Log in first.** Every page is private. Get your login credentials from the
service administrator; the session lasts until the browser closes or you log out
(sessions survive restarts as long as `web.secret_key` stays the same). Every
page has **Log out** at the right end of the tab bar.

**The tutoring-only account.** The office's tutoring coordinator uses a
`tutoring`-role account configured in `web.users` in `sentinel_config.json`.
That account always lands on `/tutoring` and can do everything there — read
sessions and weeks, import a schedule (dry run, then commit) and remove a week
— but nothing else: any other page sends it back to `/tutoring`, any other API
call answers **403**, and its tab bar shows the Tutoring tab alone. Its
password is not an API token. Adding, changing, or removing accounts is an edit
to `web.users` in `sentinel_config.json` (plus `tools/hash_password.py` for new
passwords) followed by a reload or restart.

**The build chip.** In the row under the tabs on the dashboard is a small
bordered line like `v2.2.0 · abc1234 · built 2026-08-24 10:46`. That is the
build actually serving the page. It is the confirmation that an upgrade took:
reload after upgrading and the line must change. If it has not, the new files
are not the ones running — the service was not restarted, or a different
directory was upgraded. Hover it for the full detail.

A chip outlined in blue reading **source checkout** means the service is
running from a git working copy rather than an installed package. That is
expected in the safe UI sandbox; production runs from the packaged install. An amber
**unstamped** chip means neither a package stamp nor git was available.
`/healthz` reports the same values under `build` for anything scripted.

Direct API clients may instead send `Authorization: Bearer <api-token>`. That
stateless path can read the complete API and manage schedules, exceptions,
imports, Junction mappings and VMRs. It can also start named fleet jobs and
review/apply the four guarded operations (SIP ListenPort, HttpFeedback, codec
reboot, and exact participant hangup). Live call buttons, alert
acknowledgement, monitor pause/resume and config reload remain browser-session
operations. See `docs/api.md` for the exact boundary and `docs/agent_mcp.md`
for laptop MCP setup and tool names.

**Anything that cannot be taken back asks first.** Deleting or resuming a
class, adding or removing a no-school day, restoring a cancelled class,
ending a class, dropping a room, re-dialling or pulling in a room that is
connected, Connect Now into a room that is already in a call, disconnecting
a session, retiring a VMR, deleting an external room, committing a tutoring
import and removing a tutoring week each open a warning
that names what is about to happen and to which rooms — headed **ON AIR
NOW** when the class is live. OK goes ahead; Cancel changes nothing. Pause,
Ack, Save and Copy do not ask; Cancel this class and Extend… prompt for a
reason or a time instead.

---

## 1. Dashboard — watching the fleet

Open `/`. Every codec is a row — name, school, IP, SIP address, status, and
24-hour uptime — coloured by state:

| Colour | Means |
| --- | --- |
| Green ● | OK |
| Blue ◉ | In a call |
| Amber ◐ | Warning — slow to answer, unregistered, or flapping |
| Red ✖ | Down, with how long it's been down |
| Grey ○ | Paused — `"monitor": false` in the config |

A paused room shows **n/a** in the 24h Up column — its availability is
not recorded while paused. The daily maintenance check can resume monitoring when a paused room answers.

**SIP Address** displays the live SIP URI read from the codec's `/Status` XML
(or initialized from snapshot). It immediately highlights any drift between what
is configured in `sentinel_config.json` and what the codec is actually using.

"WARN" covers four different things — unregistered, a codec diagnostics
warning, a slow response, or flapping — and only the first one found is shown.
Some codecs can run unregistered and dial
perfectly well, so amber does not by itself mean a room cannot take a class.

**To find one room:** type part of its name, school, IP, or SIP address in the
filter box.

**To see a room's history:** click its row. A pane opens with its current
details, a 24-hour sparkline, and its recent events. The **room page →** link
in that pane opens the full single-room page described below.

**To see why a room is DOWN:** the same pane shows an `Error:` line under the
status. `TimeoutError: timed out` means nothing at all is answering at that
address — the codec is off, unplugged, or on the wrong network. `Connection
refused` means something *is* answering there and turning the connection away,
which usually means the address now belongs to a different device or the
codec's web service is off. The two used to look identical from the
dashboard, and telling them apart is often the difference between a phone
call and a drive.

**To troubleshoot one room properly:** open `/room/<its name>` — the pane's
**room page →** link, or the ⓘ beside a room's name on the class board. One
page answers "what is wrong with this room, and is today unusual for it":

- **Now** — status, how long it has been in it, and the codec's model,
  firmware and uptime.
- **Last 30 days** — classes dialled, first-try rate, failures, mid-class
  drops, and whether the trend is getting worse.
- **Timeline** — the same 24-hour sparkline, one block per hour.
- **Classes** — every leg this room dialled in 30 days, with the outcome, the
  error text where there was one, and any packet loss that got flagged.
- **Config** — `sip_uri`, `auto_answer`, `monitor`, address, protocol. These
  are on no other page, and the page says outright whether Pexip can ring
  this room — which, with `dial_direction` at its default of `pexip`, is how
  every class reaches it: without a `sip_uri` Pexip has nothing to dial, and
  with `auto_answer` off nobody answers when it does.

There is nothing to click and nothing to break — it is a read-only page, and
"open codec UI ↗" goes to the codec's own web interface.

**To get a start-of-day summary:** click **Morning Sweep**. It lists the
problems by school, or says all green. This is the one to read at 7:30am and
paste into a ticket if something needs a truck roll. Each problem room carries
the time it *last answered* — a room dark since Tuesday says Tuesday, and one
that has never answered says so, which is the number a truck roll is argued
from.

**When something needs attention**, an **alerts panel** appears between the
header and the grid — one card per room with a problem, red rooms first, and
a column for class and system problems; click its header to see them all.
It is hidden while all is quiet. See
[§7](#7-alerts-and-digests) for how to read and acknowledge it.

Polling is every 60 seconds by default (`poll_interval_sec`).

---

## 2. Connect Now — placing an ad-hoc call

For anything not on the schedule: a demo, a make-up session, an
administrator's meeting. At the bottom of the Dashboard, click **Connect Now**
to expand the panel.

**To dial rooms into one of our VMRs:**

1. Select the rooms you want (Ctrl/Cmd-click for more than one).
2. Choose **Pexip VMR** and type the alias or SIP URI.
3. Click **Connect**.

The call appears below the panel as a session — one line per room showing
its state, dialing → connected — with a **Disconnect** button. The rooms
are dialled the same way as scheduled classes — Pexip rings them by default
(runbook §10) — and rooms that fail are retried automatically. Connecting a room that
is already in a call asks first: dialling out from it can drop the call it
is in.

**To dial a Zoom meeting instead:**

1. Choose **Zoom meeting**.
2. Enter the Meeting ID (8–12 digits, spaces are fine — paste it straight from
   the invite). Add the Passcode and the 6-digit Host key only if you have
   them.
3. Connect as above.

**To dial a room somebody already saved:** choose **Saved external room** and
pick it from the list. Those are the rooms in the **External rooms** panel on
`/schedule` (§4) — the Partner College meeting is entered once, under a name, instead of
being retyped out of the mail every time.

The panel previews the SIP URI as you type, and the reply tells you exactly
what was dialled. Note that a Zoom call is a plain dial-out: rooms still get
retried and hung up, but there is no Pexip participant verification, no
dial-out fallback, and no conference teardown, because Pexip knows nothing
about a Zoom meeting. The passcode and host key are shown in full wherever the
call appears — the board, the log pane, alerts and the call log. That is a
deliberate reversal: a class on somebody else's bridge is diagnosed by
reading what we dialled against the invite they sent, and the field that is
wrong is always the passcode or the host key, which is exactly what the old
truncation hid.

**To end an ad-hoc call:** click its **Disconnect**, which hangs up every
room in it. Ad-hoc calls are not on the Class Board — that shows scheduled
classes only.

---

## 3. Class Board — the live view

Open `/board`. This shows every class running now or starting within 90 minutes:

- **Pre-class readiness check (08:45 green light):** 10 minutes prior to class start, a readiness banner evaluates room reachability, Pexip VMR existence, and busy status — highlighting any issues before 08:55. The green light means **"nothing is known to be wrong"**, not "every room is reachable": short of actually dialling a room, nothing can establish that Pexip is able to ring it. The pill's tooltip says which of the two you are looking at. The same check also runs on the scheduler, so a class that is not ready raises a **Class Not Ready** alert at T-10 whether or not anyone has the board open — the alert names the blockers ("Hilltop is DOWN", "VMR 7003 missing on Pexip", "Applegate is busy in another call"). It is advisory: the class still dials at the bell.
- **A class on an external bridge says so.** Where a VMR class shows its
  alias, a class held directly on somebody else's bridge shows the room's name
  — *College SOC 150A* — and hovering it lists what is not available on such a
  class: nothing can pull a room in and nothing confirms who joined (§4,
  *Direct or bridged*). Quality figures come from each room's codec. Its readiness check is
  room-side only for the same reason — there is no conference of ours to look
  for, so "VMR missing on Pexip" is not a question that has an answer.
- **30-day room reliability:** each leg displays a rolling 30-day reliability scorecard directly at the point of decision.
- **Ranked next action:** each leg provides a smart recommended next step (e.g. Re-dial, Pull in, Check network, Check codec, Wait) with explicit rationale. Disabled buttons carry a title explaining why (e.g. *"room does not auto-answer"*, *"no SIP URI configured"*, *"external bridge call"*).

Alongside each leg it also shows **what the fleet poller independently sees** of that room. When those two disagree, the board says so — a leg reading `connected` while the poller says `DOWN` is exactly the "looks fine, class is black" case worth chasing first.

Per-room buttons:

- **Re-dial** — hang up and dial that room again, the same way it was placed. The usual fix.
- **Re-dial via codec** — only on a leg Pexip dialled (the default since #338). Switches that one room to dialling in from its codec for the rest of the class, and dials now. This is the per-room rollback; the global one is the dial-direction switch (runbook §10), which the dashboard reports in the row under the tabs — *Pexip dials rooms* or *rooms dial in*, marked *(override)* when it is not the config file's value.
- **Pull in** — have Pexip dial the room instead of the room dialling in. Useful when a codec can't get out.
- **Drop** — disconnect just that room.

Per-class: **Extend…** pushes the end time back, and **End class** hangs up every room and closes the session early.

**Drop** and **End class** always ask first; **Re-dial** and **Pull in** ask
only when the room is connected, because then they interrupt it. A room a
district closure left out (§4) is listed as `closed`, greyed out, with every
button disabled.

> **Extend… is for the lesson that is running over.** It asks for a new end
> time and shows you the one the class has now; type the time the lesson
> actually needs. A class can run at most 30 minutes past its scheduled end in
> total, however many times you extend it, and the card then shows the new end
> with a `(+10m)` marker. It is refused — with the room and the class named —
> if it would run over the next booking of any room in the class, or of the
> VMR. Nothing is dialled and no status changes: only the moment the rooms go
> off air moves, and it moves on this one class, not the series. A service
> restart during an extended class still tears down at the extended time.

> **End class waits for the codecs, and tells you what it found.** A green line
> means every room confirmed it hung up. A **red, bold** line names each room
> that did not — go and check those rooms are off air; the same failure raises
> an *Auto-Disconnect Failed* alert and is recorded per room in the call log.
> A class showing **degraded** stays degraded after you end it, and one
> showing **failed** stays failed — ending a class hangs the rooms up, it does
> not re-grade what happened. **failed** classes can be ended too: the dial
> failed, but a room may still be connected, and this is what hangs it up.

`docs/runbook.md` §1 has a table matching what the row says to what to do about
it.

You mostly won't need any of this: a room that drops after connecting is
re-dialled automatically up to twice before anyone is alerted, and a room that
never got in keeps being retried every two minutes until the period ends. A
codec that is merely unreachable is deliberately left alone rather than
re-dialled, since it's probably still in the class. A class with
auto-reconnect turned off (§4) skips the re-dial for a room that drops after
connecting — that room is treated as having left on purpose.

In the **last 5 minutes** of any class (counted to its end, including an
Extend), nothing is re-dialled automatically. A room that hangs up then — the
aide powering it off from the panel before the bell, say — stays off, and its
row reads *left near end of class*, with no alert and the class not marked
degraded. A room that was still being retried when the last 5 minutes began is
not tried again; the bell hangs it up as usual. If you do want a room back in
those minutes, **Re-dial** on the board still works.

**After a restart**, the service reclaims calls from the call log and checks
them against the codecs. Live calls keep their identifiers, unreachable rooms
are left for later checks and teardown, and confirmed drops use the normal
recovery budget. A restart never gives a room a fresh retry budget. Extended
end times and the last-five-minutes rule still apply.

**Call quality** comes from Pexip, sampled every 30 seconds. Sustained receive
packet loss above 5% degrades the leg and raises an alert. Missing readings
mean unknown; codec-only and direct external calls have no Pexip quality data.

---

## 4. Scheduling classes

Open `/schedule`.

Classes dial at the bell and end at their scheduled finish, including any
extension. Ending classes hang up before the next ones start, so adjacent
bookings hand over the room cleanly. Rooms dial in parallel; one slow room
cannot delay the others. Set `scheduling_enabled` to `false` only when you want
to stop automated scheduling; fleet monitoring and backups keep running.

Enter times in the configured local timezone (`America/New_York` by default).
The service resolves dated classes through daylight-saving changes. Keep the
host clock synchronized; clock jumps and slow scheduler ticks are recorded in
the event log.

### Reading the calendar

The top of the page is the calendar: time runs down the left, and each class
is a vertical column with its rooms named in the head. A class from 2:00 to
3:00 is a bar from the 2 PM line to the 3 PM line; a second class sits in its
own column to the right on the same scale. Colour is the class's state —
grey scheduled, blue on air, amber degraded, green completed, red failed.
Rooms dial at the start of the class, so the calendar draws no pre-roll
band.

Three ways to look at it:

- **Day** — one column per class. This is the one to use.
- **Week** — Monday to Friday, one column per day, overlapping classes side
  by side.
- **Rooms** — one column per room instead of per class. Use this to answer
  "is Applegate free at 1:30", and to see a double-booking as two bars stacked in
  the same column.

The row of checkboxes across the top of the page chooses whose classes you
are looking at, in the calendar and in the **Classes** list below it:

- **Show Local** — classes between our own rooms, in one of our VMRs.
- **Show Zoom** — classes that reach a Zoom meeting.
- **One box per partner** named in the config's `connection_types` — for
  example a partner whose VMR addresses share a domain, which the partner
  schedules and dials, or a college whose Zoom links are saved as external
  rooms with its name in them. Hover a box for what it covers.
- **Show all** — ticks every box; unticking any box unticks it.

Nothing is set per class: the type follows from the external room the class
is booked on. Untick everything but Local to see only what is ours to dial;
tick **Show all** for the whole picture of who is using which room. Hidden
classes still count as bookings — a double-booking against a hidden class
keeps its banner and its amber room name, and the banner says how many of the
classes involved are hidden. Your choice is remembered in that browser.

An amber banner means two classes want the same room at the same time; the
room's name turns amber in both column heads and both bars get a hatched
edge. **Show me** scrolls to it.

Click any class for its detail — the rooms, when each joined, worst packet
loss, and what went wrong if anything did. A class that is on air can be
ended from there. The grid does not create or move classes: use the form
below, so that changing a bell time is always an explicit edit to the series
rather than a mis-drag.

A day with more classes than fit on screen scrolls sideways; the time column
stays put. Today's view refreshes every 15 seconds.

### Build the room first

A class needs somewhere to meet: a **VMR** — the Pexip room the codecs dial
into. The **VMRs** panel is where they are made.

1. Under **Add / Edit VMR**, give it a **Name**. This is what you will see in
   the Pexip console, so make it say what the room is for: the course, the
   sites, and the year — *Spanish II — Willowbrook/WBR (2026-27)*.
2. The **Alias** is pre-filled with the next free number. That is what rooms
   actually dial. Take the suggestion unless you have a reason not to; it
   cannot be changed afterwards, because classes already on the calendar dial
   it. To renumber, retire the room and make a new one.
3. Leave **Host PIN** blank unless this room needs one. Class rooms here are
   PIN-less by default — a PIN has to be typed on the codec remote by whoever
   joins, at every bell.
4. Leave both layouts on *Default* unless this room wants a different picture.
5. Click **Save VMR**.

The room is created on the Pexip Management Node within a minute. Until then
the **State** column reads *pending*; when it is done it reads *created*. If
Pexip refuses it, the state goes red and hovering it shows why — a class is
never left quietly with nowhere to dial.

**One room per course, reused all year** — not a new room per class meeting.
The same course at the same number every week is the point. Two sections that
genuinely share a room are fine: the Classes column counts how many classes
use each.

Rows marked **unmanaged** are aliases that only exist because a class or an
import named them. They still work, and Sentinel still makes sure they exist
on Pexip, but it does not own them and will not delete them.

**Retire** removes a room from Pexip and from this list. It is refused while a
class still uses it — retire or repoint the class first.

### When the class is not on one of our rooms — a Partner College bridge

Some courses are held on the professor's own Zoom meeting rather than on a VMR
of ours: Partner College's 2026–27 classes are, and the CRC string used to be programmed
into each codec by hand. The **External rooms** panel beside the VMRs panel is
where those are saved, so `College SOC 150A` is something you pick rather than a
string you retype.

Nothing is created on Pexip for one of these. The row is only a name and a
dial string.

1. Under **Add an external room**, paste the whole address Partner College sent into
   **Paste the address they sent** — the entire string out of the mail. A
   leading `sip:`, a `:port` and stray spaces are all fine.
2. Click **Check the address**. The Meeting ID, Passcode, Host key and Domain
   appear as separate fields, and the line under them shows what a codec would
   dial.
3. **Read those four parts before you save.** This is the whole point of the
   step: a passcode typed where the host key goes still makes a real,
   well-formed address — one that dials, and simply never connects. From the
   classroom that looks exactly like a broken codec. Zoom's separator rule is
   the usual reason it happens: an empty field keeps its dot, so a host key
   with *no* passcode is `12345678901...123456@zoomcrc.com` — three dots, not
   two.
4. Give it a **Name**. That is what you will pick on the class form, in the
   CSV import and in Connect Now, so name it the way the course is referred
   to: *College SOC 150A*. It has to be unique.
5. Click **Save room**.

A bridge that is not Zoom — a partner's SIP room, a Teams gateway — is
accepted as typed and checked only loosely; the strict field rules are Zoom's
own, so only Zoom gets them.

**There is no edit.** A meeting that moves is a new room, and the old one is
deleted — otherwise repointing a saved room would change what next Tuesday's
class dials with nothing on that class having changed. **Del** is refused
while an active class still dials the room, and the refusal names the classes;
repoint them first. Deleting is safe for history either way: every class that
already ran froze the string it actually dialled.

### A Zoom meeting we set up for someone

When a teacher asks for a Zoom meeting with a DL room in it, the meeting can be
created from Claude rather than in the Zoom admin portal. Claude
creates it under the teacher's Zoom account with the settings a room needs
(join before host, no waiting room, no end-to-end encryption), saves its
address as an external room, books the class, and drafts the email with the
join link for you to send. It shows you what it is about to create, and tells
you if Zoom overrode any of the room settings. There is no button for this on
the dashboard. The teacher must have a licensed user account in the configured Zoom organization.

### Add a recurring class

1. Under **Add / Edit Class**, leave Repeats on **Every week (a series)**.
2. Fill in the Name, then say where the class meets. **Meets on** chooses
   between the two:
   - **A VMR of ours** — pick the **VMR** from the list, the rooms you built
     above. (*Other — type an alias…* is there for a room that already exists
     on Pexip and has no entry here.)
   - **An external room** — pick one of the rooms from the External rooms
     panel, and see *Direct or bridged* below for the tick box under it.

   It is one or the other, never both.
3. Fill in Start/End Time, Start Date and End Date.
4. Tick the days of the week (Mon = 0).
5. Select the participating rooms (ctrl-click for more than one).
6. Leave **VMR Layout** on *Default* unless this class needs a different
   picture — see below.
7. Leave **Auto-reconnect dropped rooms** ticked unless this class is allowed
   to end early — see below.
8. Click **Save**.

### Direct or bridged — the choice on an external class

Under the external room picker is one tick box, **Bridge through a VMR**. It
is off by default, and off is the normal case.

**Direct** (unticked): every room dials the Partner College bridge itself, and nothing of
ours is created — there is no conference for Pexip to be in. Be clear about
what that costs, because the board cannot make up for it:

| | Direct | Bridged |
| --- | --- | --- |
| Retried at the bell if a room never joined | yes | yes |
| Re-dialled if a room drops mid-class | yes | yes |
| Hung up at the end of the period | yes | yes |
| **Pexip dial-out fallback / "Pull in"** | **no** | yes |
| **Confirmation that a room actually joined** | **no** | yes |
| **Packet-loss and quality figures** | **no** | yes |

The three "no" rows are all the same fact: those are things only our own
Management Node can do, and on a direct class it is not in the call. Nothing
else can pull a room in — if a codec cannot get out, somebody dials from the
codec's own UI.

**Bridged** (ticked): a class VMR is created as usual, our rooms join it, and
Pexip dials the Partner College bridge into the conference. Everything in the right-hand
column comes back, because the class really is on a conference of ours. It
costs a VMR and one more leg to go wrong, so use it for the class that needs
it: one that is large, or a bridge that will not accept our rooms.

You do not pick the alias for a bridged class — the server takes the next free
number and the room appears in the VMRs panel under the class's name, exactly
as a hand-built one does. Switch that class back to direct later and the VMR
stays in the list with **0** classes; retire it there when you are sure. The
number is never handed out again, deliberately: the conference may still exist
on Pexip, and reissuing it would put two unrelated courses in one room.

### The picture rooms see

**VMR Layout** is how Pexip arranges the rooms on screen. *Default* uses the
layout set in `sentinel_config.json` (quad split, in our install); pick another
one for a class that wants something else.

The layout is applied **when Sentinel first creates the room on Pexip**.
Changing it on a class whose VMR already exists does nothing to that room —
that one has to be changed in the Management Node by hand. The note under the
field says so too.

### Classes that end early

Some classes finish before the bell: the teacher hangs up, and pulling the room
back into the VMR is wrong. Untick **Auto-reconnect dropped rooms** on that
class and a room that connected and then drops is recorded as having left,
with no re-dial and no "Room Lost From Class" alert. The class list marks such
a class *may end early*.

This only covers rooms that had already joined. A room that never got into the
class is still retried exactly as before, and you can always re-dial any room
by hand from the class board. Editing the tick box applies from the next class
onward; one already on air is unaffected.

Every class, ticked or not, already behaves this way in its last 5 minutes
(§3): a room that drops then is not re-dialled.

The service expands the series into dated classes 14 days ahead, re-expanding
nightly at 02:00. Rooms are dialled at the start time and hung up at the end.

### Add a one-off class

Same form, but set Repeats to **Once (a single class)** and give a single
Date. A guest speaker or a make-up session. It behaves exactly like any other
class — same dialling, recovery, teardown and call log — and it conflicts
against recurring series normally. You can't book one in the past.

### Edit, copy, pause, or delete

- **Edit** loads the class back into the form. Classes already running are not
  disturbed.
- **Copy** pre-fills the form from an existing class with "(copy)" appended —
  edit the period or dates and Save. This is the fast way to build next term
  from last term, and it works on retired classes too.
- **Pause** puts the class on hold: Sentinel stops dialling out, checking readiness,
  or taking automated action for it, but the class remains visible in the schedule
  and calendar marked with *· paused*. Future upcoming sessions are marked *paused*.
  Use this for classes managed by another system or temporarily on hold.
  Click **Resume** to restore normal automated dial-out without needing to recreate the class.
  Resume asks first — it dials, including any class later today — and so does
  unticking **Paused** on the class form when editing. Pause does not.
- **Delete** *retires* the class: it stops being scheduled and upcoming
  sessions are cancelled, but everything that already ran stays in the call
  log and the reports. A class that is on air when you delete it runs to its
  scheduled end. The slot it used is immediately free for something else.

Finished one-offs fold away by default — tick **show finished classes** to see
them.

### Holidays and snow days

Under **No-School Days**, fill in the form top to bottom:

1. **District** — **All** (the default) shuts every district: every class that
   day is cancelled. Pick one district — Tech North and Tech South are in the list too —
   when only that district is closed.
2. **Date** — today, unless you change it. Any later date works; past dates
   are not offered.
3. **Delayed until** — leave blank to close the district all day. For a
   delayed opening, enter the time school starts: 08:00 plus the delay, so a
   2-hour delay is 10:00. Classes starting before it run without the
   district; classes starting at or after it run as normal. Needs a district,
   not **All**.
4. **Reason** — Snow day (the default), Delayed opening, Holiday or Other.
5. **Confirm.** Before anything is saved, a warning lists what will happen:
   which classes are cancelled, and which run without the closed district and
   which rooms they will still dial. OK saves it; Cancel changes nothing.

When one district closes, each class with a room there is handled on its
own. A class needs two sites to run:

- **Two rooms, one of them closed** — cancelled. Neither room dials.
- **Two or more rooms still open** — runs with the open rooms only.
- **A real outside participant is expected**: the far end counts as a site,
  so one open room with the professor on Zoom still runs. The class editor
  has an **An outside participant is expected** checkbox. Leave it off for
  a Zoom meeting containing only our own rooms; that bridge adds no site.
  Existing outside classes keep their previous behavior until edited.

It works the morning of, not just in advance: the day's classes change at
once, on the calendar and on the board. A class already on air is left alone.
On the calendar a class running short says so on hover, and its panel lists
the closed rooms as **closed — not dialled**; on the board they show as
`closed`, greyed out, never red.

If the closure is called off, **Delete** its row — the classes are put back
with all their rooms. Two districts closing the same day are two rows,
deleted separately. **Restore** on one occurrence cannot override a closure;
remove the closure row to bring its classes back.

### Cancelling one class

A no-school day acts on a whole district. To call off just one class —
"no Spanish II a week from Tuesday" — click the class on the calendar and use
**Cancel this class** in the panel that opens. It asks for a reason; the reason
is optional, and it is what shows on the block when you hover it later.

The block stays on the calendar as hatched grey, so the slot still reads as
spoken for rather than simply vanishing. Nothing dials at the bell, and the
class is not counted as missed — it did not fail to run, it was told not to.
Every other date in the series is untouched.

**Restore** on the same panel puts it back, after asking. That only works
forward: once the day has passed, a cancelled class stays cancelled. A class
a district closure called off is refused here with the closure named — delete
the closure's row under No-School Days instead.

A class already on air cannot be cancelled here — use **End class** on the
Class Board, which hangs the rooms up now.


### If it refuses to save

The most common reason is a **conflict** — another class already uses one of
those rooms, that VMR alias, or that external room, at an overlapping time.
The message names the clashing class. An external room is exclusive exactly as
a VMR alias is: two classes cannot sit on one Partner College meeting at once, because
the far end is one room and cannot be in two lessons. Retired classes never
conflict.

---

## 5. Importing a term

On `/schedule`, under **Import a Term**. The switch at the top picks where the
term comes from: **DL Junction export** (the default) or **Spreadsheet (CSV
template)**. Both work the same way — choose the file, **Validate (dry-run)**,
read the report, then **Commit import**. Switching source, choosing another
file or changing an option throws away the dry-run, so Commit is only ever
for the file and settings on screen. The page remembers the source you used
last.

### From a DL Junction export

1. **Choose the export** exactly as DL Junction produced it.
2. **Validate (dry-run).** Days come from the course name where it has them
   (`M/W`, `T/TH`) and default to Monday–Friday otherwise — a defaulted day
   is shown in amber, so check those. A VMR is allocated per course.
   **Hide proposed times** leaves out courses whose times are still proposed.
3. **Sites with no codec.** A site named in the export that is not one of our
   rooms (usually a college) is listed under the report. Give each a SIP URI,
   a Zoom meeting ID, or a room name — ours or a registered external room —
   and click Save; the answer is kept for next term. Then validate again.
4. **Commit import.** Re-importing a term updates the classes it already
   created (`would update`) rather than duplicating them.

### From the spreadsheet template

For a term that is not in DL Junction.

1. **Download the template.** It comes with the column headers, one filled
   example row, and — below a blank line — the exact list of room names to
   use. Everything from that blank line down is reference, not data.
2. **Fill in your rows.** One class per row. Use `days_of_week` +
   `start_date` + `end_date` for a recurring class, or `date` on its own for a
   one-off — not both. Separate multiple rooms in `participants` with a
   semicolon, using the exact names from the reference list.
3. **Say where each class is held**, in one of two columns and never both:
   - `vmr_alias` — a VMR of ours, as before.
   - `destination` — the **name** of a room from the External rooms panel,
     spelled as it was registered (`College SOC 150A`). Case does not matter.
     Leave `vmr_alias` empty on that row; a row with both is refused, the same
     way the class form refuses it.

   `external_mode` goes beside it: `direct` (or blank, which means the same)
   or `bridged`. It only applies to a row that has a `destination` — put it on
   a VMR row and the dry-run says so rather than quietly importing a class
   that is not where you thought. A bridged row is allocated its VMR alias
   during the import; you do not type one.

   **A file without those two columns imports exactly as it always did.**
   Last term's spreadsheet needs no editing, and every message it can produce
   is the message it produced before.
4. **Validate (dry-run).** With **Spreadsheet** selected, choose the file and click Validate.
   Nothing is written. You get a per-row report of every problem: bad times,
   unknown room names (with the nearest match suggested — usually a typo),
   an unknown external room in `destination` (suggested the same way, since
   the cause is the same typo), conflicts against the existing schedule, and
   conflicts between two rows of your own file — including two rows booking
   one external room at overlapping times.
5. **Commit import.** Only available once the dry-run is clean. It re-checks
   everything from scratch before writing, so if someone else claimed a slot
   in the meantime it stops and tells you.

Import is all-or-nothing per file: one bad row means nothing is written. Fix
and re-validate. Imported classes are ordinary classes afterwards —
indistinguishable from anything typed by hand.

---

## 5a. The schedule in private storage

Term import (§5) is for bringing a term in from DL Junction or a spreadsheet. This is a different
thing: keeping a copy of the *whole* schedule in the private site repo as a record of the
server, so a wide change can be reviewed as a diff before it lands and so it
is obvious when the server and the repo have drifted apart.

The whole schedule — every class, every no-school day, every cancelled
instance, the meeting rooms and the outside destinations — comes out as six
files:

```
schedule/
  classes.csv            one row per active class
  no_school_days.csv     date, reason, district (blank = every district),
                         until (blank = all day, HH:MM = delayed opening)
  cancellations.csv      class, date, reason
  rooms.csv              the VMRs we manage
  outside_destinations.csv
  EXPORTED_FROM.json     when, from which server, and a fingerprint
```

### Getting a copy

In a browser, signed in: **`http://<server>:8090/api/schedule/export`**
downloads `schedule.zip` with those six files in it. That is the easy way and
it needs nothing installed.

On the server itself, or from a laptop on the district network:

```
python_embed\python.exe tools\schedule_sync.py --export
python tools/schedule_sync.py --export --url http://<server>:8090
```

The export never changes anything. The one thing it does write back is a
stable `key` for any class that has not been exported before — the identity
that lets the same class be recognised across exports — so the second export
of an unchanged schedule is byte-for-byte identical to the first.

### Looking at what changed

Put the files in the private site repo and read `git diff schedule/`. Because the export
is byte-stable, everything the diff shows is a real edit somebody made on the
server. Nothing here is noise, which is the entire point.

To compare without git — "has anyone touched the schedule since Friday?" —
point the tool at a directory:

```
python tools/schedule_sync.py schedule --diff --url http://<server>:8090
```

It prints a plain diff and exits quietly when there is none.

### Applying edited files to the server

There is no dashboard button for this; it goes over the API, to the running
server, with nothing copied and the service left up. `POST
/api/schedule/apply` — the MCP tool `apply_schedule` — takes all five CSVs
and the `base_fingerprint` of the export they were edited from. With
`dry_run` it shows exactly what it would create, update, retire and cancel,
and writes nothing. It refuses, with the diff, if the server's schedule
changed since that export, rather than quietly discarding that change;
`force` overrides that. Before the first write it copies the database to
`backups\schedule_apply_<stamp>\`. It answers with the files as they now
stand: put those in `schedule/` and commit them. One class, room or
destination does not need any of this — change it on `/schedule`.

`SYNC_SCHEDULE.bat` is the offline fallback, for when the service is down:
it runs on the server with the service stopped, shows the same plan, and
writes nothing until you type `YES`.

A class missing from the files is **retired**, not deleted — it stops
running, and everything it ever did stays in the call log and the reports.
If the server refuses a stale fingerprint, export again, reconcile the diff,
and dry-run the reviewed files. Use `force` only after deciding to replace
the intervening server changes. The offline maintenance-window procedure is
in [runbook §17](runbook.md#17-pushing-a-schedule-change).

---

## 5b. Tutoring — the Zoom tutoring sessions

The **Tutoring** tab (`/tutoring`, linked from every page's header) watches the
virtual tutoring program: tutors and students on Zoom, no codecs. For each
session it asks Zoom **did the meeting start on time, how many people joined,
and where did it depart from the schedule** (late start, early end, too little
time with two people in the meeting). It is separate from the DL classes in
every way: its own schedule, its own tables, no rooms, no alerts, and a snow
day does not cancel a tutoring session (tutoring is virtual). A session's
status and flags only colour and label the tab.

### What you see

- **A banner** when something stops the tab from checking Zoom. Until the
  Zoom Server-to-Server app exists it reads *Zoom API not configured*: the
  sessions are listed, but every session in or past its time reads
  **Unknown**. That is expected, not a fault (runbook §19).
- **The calendar** — the Schedule tab's calendar, with *Rooms*
  replaced by *Tutors*. Time runs down, 7 AM to 5 PM like the Schedule tab,
  stretched in whole hours to take in any session outside it (an evening
  session runs the grid on past 5 PM); each session is a block coloured by
  its status, with the status word on it, named by its course and the
  student's district (*Math - Southwood*). Four views:
  - **Day** — one column per session on the chosen day.
  - **Week** — one column per weekday, Monday to Friday, plus Saturday or
    Sunday only when that week has sessions on them.
  - **Tutors** — the chosen day, one column per tutor (by Zoom email, else
    name), with how many sessions each has and how many are flagged.
  - **Districts** — the chosen day, one column per student district, with
    how many sessions and tutors each has and how many are flagged. The
    blocks name only the course, since the column names the district;
    sessions from a sheet with no District row share a *No district* column.

  ‹ / › step a day (a week in Week), **Today** comes back, and the date box
  jumps anywhere. On today a red line marks *now*. **Click a block** for the
  detail drawer: status, scheduled and actual times, start and end against
  the schedule, time together, head counts (*in now* while live, then *peak*
  and how many *joined*), tutor, meeting ID, and a timeline of the
  anonymous joins and leaves. Escape closes it. The address bar keeps the
  view and date (`/tutoring#view=tutors&date=2026-10-13`), so a link to a
  particular day can be sent and a refresh lands in the same place.
- **Sessions** — every session in the calendar's week as a table, with each
  one's flags.
- **Variances** — see below.
- **Import schedule** and **Imported weeks**, below. **View** beside an
  imported week moves the calendar to it.

The statuses, in the order a session moves through them:

| Status | Means |
|---|---|
| Scheduled | More than 10 minutes before the start. Nothing checked yet. |
| Waiting | Within 10 minutes of the start, or the first 5 minutes of the session, and the meeting has not started. "Meeting already open" means the link is busy with the session before. |
| Live | The meeting is running. A late start shows as Live with its delay; the verdict comes at the end. |
| Completed | The meeting ran during the session and started within 5 minutes of the scheduled time. |
| Late start | It ran, but started more than 5 minutes late. |
| Not started | No meeting by 5 minutes after the start (or none in Zoom's report afterwards). |
| Unknown | No verdict: Zoom is not configured, the meeting is not on the configured Zoom account, or Zoom could not be read. Never a failure on its own. |

A status reached after the session (Completed, Late start, Not started) is
provisional until Zoom's report confirms it, usually 15–30 minutes after the
end; the card says *Waiting for Zoom's report* until then. The thresholds are
in `sentinel_config.json`'s `tutoring` block (`docs/configuration.md`).

### Variances — where the meeting departed from the schedule

Once Zoom has been checked, a session can carry **flags**. They are
labels, not statuses — a session can have several — and they never raise an
alert:

| Flag | Means |
|---|---|
| No meeting | No Zoom meeting during the session (the Not started status). |
| Late start | The meeting started more than 5 minutes after the scheduled start. |
| Ended early | The meeting ended more than 5 minutes before the scheduled end. |
| Limited time together | Over the session, two or more people were in the meeting at once for less than 75% of the scheduled time. "Never two people in the meeting at once" when it was none. |

The thresholds are `late_start_grace_min`, `early_end_grace_min` and
`min_together_pct` in the `tutoring` block (`docs/configuration.md`); the
Variances panel's subtitle shows the ones in force. "Two people" is a count —
Sentinel does not know which person is the tutor — so a tutor waiting alone,
or a student alone, both count as one.

Where to see them:

- **On each calendar block**, a narrow **ran bar** down the right-hand edge
  fills where the meeting was actually running inside the scheduled time. An
  empty top is a late start, an empty bottom an early end, an empty bar no
  meeting. Flagged blocks carry ⚠ before the course and the flags in short
  (`LATE 9m · EARLY 20m · 2+ 40%`); hover or open the drawer for the full
  sentences.
- **Flagged only** dims every session without a flag, so the flagged ones
  stand out in any view.
- **The Variances panel** for the calendar's week: how many sessions could be
  checked at all, a count per flag (click one to narrow the list to it — and
  the calendar's dimming too, while Flagged only is on), the flagged sessions (click a row to open it on the
  calendar), and a **by tutor** rollup (click a tutor for their day in the
  Tutors view).

Until the Zoom app exists every session reads Unknown, so **nothing is
flagged — that means no Zoom data, not "no variances"**, and the panel says
so. While a session is running, or before Zoom's report arrives, the figures
come from live polling (an end can be up to a poll late); the report replaces
them.

Head counts include the tutor. They are counts only: Sentinel never stores a
participant's name, email or Zoom account — only when someone joined and left,
anonymously. Two courses on one Zoom link (a tutor's personal meeting ID,
used back to back) are told apart by time: each session counts only who was
in the meeting during its own scheduled time.

### Importing the schedule

The tutoring coordinator's spreadsheet, saved as CSV (*File → Download →
Comma-separated values*, or *Save As → CSV UTF-8* in Excel):

```text
10/5/2026,TO,pending,Monday,Tuesday,Wednesday,Thursday,Friday,Total
Course Title:,Math,,6:00-7:15,,8:45-10:00,8:45-10:00,,3.75
Virtual Tutor:,A. Tutor,,,,,,,
Virtual Tutor Email:,atutor@example.org,,,,,,,
Zoom Link:,https://zoom.us/j/2125550123,,,,,,,
District:,Southwood,,,,,,,
Course Title:,Social Studies,,4:00-5:05,3:05-3:30 4:00-4:40,4:00-5:05,3:00-3:30,,3.75
Virtual Tutor:,B. Tutor,,,,,,,
Virtual Tutor Email:,btutor@example.org,,,,,,,
Zoom Link:,https://zoom.us/j/2125550456,,,,,,,
District:,Centerville Valley,,,,,,,
```

- **The header row** starts a week. Column A is the date of that week's
  **Monday** (another weekday is refused). The day columns are found by their
  names, so their order does not matter, and Saturday/Sunday columns are
  fine. **Total** is the course's weekly hours. Any other column — the
  sheet's *TO* and *pending* — is ignored. A file can hold several weeks, one
  header row each.
- **A date range covers a whole enrollment.** When *TO* is followed by an
  end date — `9/10/2026,TO,12/31/2026,Monday,...` — column A is the first
  day and that date the last (neither need be a Monday, and the sheet's
  `09-10-2026` form is read too), and the blocks under the header repeat
  every week in between. One header per student covers the year. *TO
  pending* is still a single week, as above; for a student with no end date
  write one (the operator's rule: June 30). A range is never imported for weeks
  before the current one, so re-importing the year's file in February leaves
  the autumn alone, and every week a range spans counts as a week in the
  file even when no session falls in it.
- **Days Off.** A `Days Off:` row anywhere in the file lists dates on which
  no session is created, under any header: single dates or ranges,
  `Days Off:,11/26/2026-11/27/2026,12/21/2026-1/1/2027`.
- **Then one block per course**: *Course Title* (the course in column
  B, its times under the day columns, its weekly hours under Total), then
  *Virtual Tutor*, *Virtual Tutor Email* (the tutor's Zoom account on the configured Zoom account),
  *Zoom Link* and *District* (the student's school district), each with its
  value in column B, in any order. The district is what the tab shows after
  the course (*Math - Southwood*) and what the Districts view groups by; it is
  free text, not checked against the DL districts. A block with no District
  row still imports, with a warning, and its sessions show the course alone.
- **A day cell can hold more than one session**, separated by spaces or
  commas: `3:05-3:30 4:00-4:40` is two sessions.
- **AM or PM.** The sheet does not say, so Sentinel decides: a start at **7
  to 11 o'clock is AM; 12 and 1 to 6 o'clock are PM**. `8:45-10:00` is a
  morning session and `6:00-7:15` an evening one (18:00–19:15). The end is
  whichever reading comes after the start, so `11:30-12:15` ends at 12:15 PM.
  Writing `am` or `pm` in the cell (`6:00am-7:15am`) overrides the rule, and
  24-hour times (`13:00-14:00`) are read as written. **Check the Resolved
  column in the preview** — it shows every time as 24-hour beside what the
  sheet said, and which rule decided it.
- **The Zoom link** may be any join link — `zoom.us/j/…`, an
  `example.zoom.us` link, one with `?pwd=` on the end (the passcode is
  thrown away, never stored) — or just the meeting number. A personal link
  name (`zoom.us/my/…`) is refused: it has no number in it.
- **Totals are checked.** If a course's sessions do not add up to its Total,
  the preview warns. It is a warning only — the import still works.

To import: **Choose File**, then **Preview**. The preview lists every session
it found with its resolved time, any **errors** (in red, each naming the
spreadsheet row — fix them in the sheet and preview again) and **warnings**
(amber, worth a look), and for each week how many sessions are *new*, *kept*
and *removed*. When it looks right, **Commit**.

A commit **replaces each week in the file** with the file's sessions. A
session that is unchanged — same date, times, course and Zoom link — keeps
everything already observed about it (its district and tutor are updated
from the file), so re-importing a corrected sheet in
the middle of the week loses nothing. Sessions the new file no longer has are
deleted. Weeks the file does not mention are left alone.

To take a week back out (the wrong file, say), use **Remove** beside it under
**Imported weeks**. That deletes the week's sessions and what was observed
about them; re-importing brings back the schedule but not the observations.

The import is also available to the agent (`import_tutoring_schedule_dry_run`
/ `_commit`, `docs/agent_mcp.md`) with the same preview-then-commit steps.
The reviewed file for the school year is kept in private storage as
`schedule/tutoring/<year>.csv` (date-range form, one header per student);
to change the schedule, edit that file and import all of it again — the
commit replaces every week the file covers, so a file holding one student
would empty those weeks of everyone else.

---

## 6. Reports

Open `/reports`. All eleven reports are on one page.

1. Pick a **Range** — This week, Last week, This month, Last month, Last 90
   days, or Custom with your own dates (up to 400 days).
2. Optionally set a **Scope**: All, or narrow to one School, Room, or Series.
3. Click **Run**.

What you get:

| Report | Answers |
| --- | --- |
| Class Delivery | Did classes run? The headline success and clean-run rate |
| Per-Series Reliability | Which classes give the most trouble |
| Time to All Rooms Connected | How long before a class is actually ready |
| Room Reliability | Which rooms fail to join |
| Endpoint Uptime | Which codecs are down, in school hours and overall |
| Usage Minutes | Delivered call minutes per room |
| Errors & Failures | What went wrong, by cause, against the previous period |
| Service Self-Report | Whether Sentinel itself stayed up |
| Media Quality | Packet loss by room (needs Pexip) |
| Schedule Inventory | How many classes, and the busiest moment |
| Exception Day Impact | What holidays and snow days cancelled, per district, and which classes ran short |

**To export:** each section has its own **Export CSV** link, built from the
range and scope currently on screen.

**To print:** click **Print**. The controls drop out and sections avoid
breaking across pages — this is the term packet.

A couple of notes on reading them. "School (at the time)" columns are frozen
from when the call was placed, so a room that changed buildings mid-year keeps
its old classes under its old school. And some counts only exist from July
2026 onward, when the underlying events started being recorded — earlier
ranges show no data for those, which isn't a fault.

---

## 6a. Configs — codec configuration backups and diffs

Open the **Configs** tab (`/configs`). It is read-only towards the codecs:
nothing on it sends a setting to a codec. It answers three questions about
every codec room: when was its configuration last backed up, when was it last
confirmed unchanged, and does it still match the approved baseline?

The baseline is the `codec_configs/` folder that ships in the package — the
files `tools/snapshot_codec_configs.py` writes and git keeps. The service
loads them when it starts, along with the dates in their `_manifest.json`.
After that it keeps its own history: a new version only when a room's
configuration actually changes, so a nightly read that finds the same config
stores nothing new.

**When it reads.** Every evening from 18:00 (outside school hours) the service
reads every monitored codec, then retries up to twice, an hour apart, for the
rooms that did not answer. **Check all now** does the same read on demand,
and each row's **Check now** reads that one room, paused or not. A room
whose monitor flag is off on the dashboard is not read at night and shows
as **Paused (not monitored)**: a cart that is powered down is not a
problem to look at. Reads are plain GETs, queued on the same one-at-a-time
job runner as the agent tools, so a read never runs beside a ListenPort or
reboot apply; if one is running, Check now says so (409). Each read raises or
resolves the `Config drift` alerts (§7).

**The table**, oldest confirmation first:

| Column | Meaning |
|---|---|
| Status | **Matches baseline**, **Drifted (N settings)**, **Different codec**, **Unread since …**, **Never read**, **No baseline**, or **Paused (not monitored)** |
| Last backed up | The last read that got the configuration |
| Last confirmed unchanged | The last read that matched the baseline |
| Last change seen | The last read that found a different configuration from the one before |
| Baseline | When the baseline file was captured, and which file |
| Firmware / serial | From the latest read |

A room that does not answer keeps its last good version and shows **Unread
since** the last good read, with the error and what that last read found. It
is never shown as unchanged or drifted. A codec with a different serial (or a
different firmware family) than its baseline shows as **Different codec**,
not as hundreds of drifted settings. The **Show** filter narrows the table to
rooms that need a look, drifted rooms, different codecs, unread rooms, or
rooms not confirmed in N days.

**A room's history.** Click a room name for its versions, newest first: when
each was first and last seen, whether it is the baseline file or a read, its
firmware, and how many settings changed from the one before. **Download**
gives a version in the same form as the committed file. The room page has a
short **Codec configuration** block with the same status and a link here.

**Comparing two configs.** Pick a room and a version for A and for B: a
room's baseline against its latest read, two versions of one room, or two
different rooms (Hillside DL Room 1 against 2, or a replacement codec against
the room it replaced). Differences are grouped by section and split into
changed, only in A and only in B, as full `xConfiguration Path: value` lines,
so a value can be copied straight back onto a codec by hand. Settings that
move by themselves, and settings only one side's firmware has, are hidden and
counted; tick **show all** to list them. A changed `SIP ListenPort` carries
the same warning the drift alert does.

Accepting a new baseline from this page is not built yet: accept a change
the way §7 describes, through the snapshot tool and a commit.

---

## 7. Alerts and digests

Alerting is **in-app only, by design** — no email, no Teams, nothing to
configure. Everything the service wants a human to know lands on the
**alerts panel** at the top of the Dashboard.

**Reading the panel.** It is hidden while nothing is wrong. When it appears,
each room with a problem gets **one card**: the room name and IP on top, then
one line per problem — the same problem repeated is folded into one line,
`Device DOWN ×3  08:15–08:26`. Red rooms come first. Problems that are not
about one room (a class that would not hang up, packet loss across a class,
Sentinel itself) are in a **Classes & system** column beside the rooms.
Collapsed, the panel shows one row of cards and `+N more`; click the header
to see them all and the last 24 hours of resolved alerts. The codec grid
slides down to make room.

**A quiet panel is not always all-clear.** A room that is still broken after
its alerts were acked stays on the panel as an **outlined** card — "Still
DOWN. Its alerts are acked; it stays here until it recovers." It means nobody
is being alerted about a room that is down right now.

**Acknowledging.** Every card has its own button, next to what it clears:
**✓ Ack room (N)** acks everything that room has open, and **✓ Ack** on a
class or system card acks that one. **✓ Ack everything** at the top acks the
lot — handy when a switch takes a dozen rooms down at once. You don't need to
ack everything: device alerts such as `Device DOWN`, `Unregistered`, `Codec
Diagnostic Error`, and `Flapping` clear themselves the moment the room comes
back healthy, marked `auto — recovered`.

**An ack is a snooze, not a fix.** If the room is still down or warning an
hour later, a **Device still failing** alert comes back — red if the room is
down, amber if it is warning — and says when you acked it. Acking again buys
another hour. The only thing that ends it for good is the room recovering. A
room that stays down all day will therefore re-alert about once an hour
during school hours; that is deliberate, and it is what stops an outage
disappearing because somebody cleared the panel in the morning.

**Flapping rooms now alert too.** A room dropping and recovering every few
minutes never stays down long enough to look like an outage, so it used to be
a dashboard chip and nothing more. It now raises one amber `Flapping` alert
when the pattern is confirmed — three deaths within an hour — and does not
nag while the flag is held. A codec's own reboot no longer counts towards
that, so the alert means the room really is dying repeatedly: look for a
power or network fault in the room rather than rebooting the codec again. If
a room shows the `flapping` chip but no alert, another warning (usually
`unregistered`) claimed it first; only one reason is shown per room.

**The overnight story.** The expanded panel ends with a dimmed *recently
resolved (24h)* section — what fired while nobody was watching, and how it
ended. Alerts survive a service restart and are kept for 30 days; the same
data is at `GET /api/alerts`.

Device transition alerts are gated on `school_hours` (07:30–15:30 by default),
so a codec dying or reporting a new Error-level diagnostic at 16:00 is
deliberately silent. Recovery is not gated — an overnight alert clears itself
as soon as the room is back, even at 05:00.

**Config drift.** A `Config drift` alert means a setting on a codec no longer
matches the snapshot committed in `codec_configs/` — somebody changed it on
the codec's own web UI, and nothing else would have noticed until it broke a
class. The message names the room and each setting as `path: was -> now`.
The service checks every evening (§6a) and on **Check now** on the Configs
tab; the laptop tool still works the same way when you are on the network:

```
python tools/snapshot_codec_configs.py --check-drift
```

Neither writes anything to a codec. The laptop tool does not touch the
snapshots either; add `--no-alerts` to see the comparison in the terminal
without raising anything.

To *fix* the room, put the value back yourself (the alert says what it was);
to *accept* the change, re-run the snapshot tool without `--check-drift`,
commit the result, and ship it in the next package — the service's next read
then matches the new baseline and resolves the alert on its own. A codec that
would not answer is reported as `unread` and raises no drift alert. Settings that appear or disappear because
of a firmware upgrade are counted in the message but are not treated as
drift.

**Digests.** Two scheduled reports, built from the same code as `/reports`,
are written to the `reports/` folder next to the service as print-ready HTML
— open one in a browser and Ctrl-P for a PDF:

- **`weekly-YYYY-MM-DD.html`**, Fridays after 16:00 — the week's classes and
  the service's own health.
- **`monthly-YYYY-MM.html`**, on the 1st at 06:00 — the month just ended.

The newest 12 of each are kept, like backups. The log pane notes each write;
if one cannot be written, that raises a `Report Write Failed` alert on the
panel.

---

## 8. Checking the service is alive

`http://<server>:8090/healthz` returns **200** only while the service is
genuinely working, and **503** with a list of problems when it isn't. It
holds each background thread to its own cadence, so a process that is serving
pages while the scheduler has silently stopped reads as *down* — which is the
case worth catching, since nothing else would notice until a class failed to
connect.

`tools/watchdog.py` is the outside witness, run from Task Scheduler every few
minutes (see the [one pager](one_pager.md)). It's edge-triggered: quiet on one
failed check, one alert after two, a reminder at most hourly, and one when it
recovers.

**If the service looks wrong:** load `/healthz` first — it names the stuck
component. Restarting is safe at any time, including mid-class: the service
reclaims calls in flight from the call log and takes back responsibility for
hanging them up, then checks each room against its codec rather than trusting
what the database last knew.

---

## 9. Backups and restore

The database is copied every night at 03:00 to
`backups\sentinel_history-YYYY-MM-DD.db`, and the newest 14 are kept. A failed
backup raises an alert and is retried.

**To restore:**

1. Stop the service.
2. Rename or move the current `sentinel_history.db`.
3. Copy the backup you want into place, renamed to `sentinel_history.db`.
4. Start the service.

Schedules and the call log are the only irreplaceable data — poll history
rebuilds itself.
