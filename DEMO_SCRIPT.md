# GullyPark Nagpur: two-minute demo script

Problem 1: Hidden Parking in Nagpur's Side Lanes.

The order follows the driver's journey: **see the board, check the lane, park, and prove it worked.**
Spoken lines are in quotes and come to about 250 words, which fills two minutes once the clicking is included.

## Before you walk up (5 minutes)

1. Start the app on the laptop:

   ```powershell
   .\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000
   ```

2. Get the two PINs (they are also printed when the server starts):

   ```powershell
   .\.venv\Scripts\python.exe -m security
   ```

3. Open four browser tabs and leave them in this order:

   | Tab | Address | Prepare it |
   |---|---|---|
   | 1 Signboard | `http://localhost:8000/signboard?lane_id=1` | Nothing |
   | 2 Driver | `http://localhost:8000/lane/1` in a **narrow window** (phone width) | If it opens in 3D, tap **Lite List** |
   | 3 Attendant | `http://localhost:8000/attendant` | Enter the attendant PIN; keep lane "WHC Road - Lane 3" selected |
   | 4 NMC | `http://localhost:8000/admin` | Click **Reset Demo Data** and enter the NMC admin PIN. Then, under "Is it working?", type a "before" count for WHC Road (for example 18) and click **Save as new "before"** |

4. The PIN boxes are now out of the way. Do not reload tab 4, because the NMC page forgets its PIN when the tab closes.

## The script

### 0:00 – Problem (15 s) · no clicking

> "On WHC Road in Dharampeth, cars double-park on the main road while a legal side lane sixty metres away sits half empty. Drivers don't know the lane exists, can't tell if it has space, and don't trust that parking there is allowed. GullyPark fixes those three things without any new hardware."

### 0:15 – Tab 1, Signboard (20 s)

> "It starts with a printed board at the mouth of the lane. It costs one flex print. A driver scans the QR code. No app to install, no login."

Point at the QR code and the lane name.

### 0:35 – Tab 2, Driver (35 s)

> "This is what opens on the phone. One card: the lane, how many bays are free right now, and a badge saying NMC has approved it and what size of car fits. It works in English, Hindi and Marathi."

Tap **हिंदी**, then **EN**.

> "One tap holds a bay for ten minutes and opens Google Maps to the lane."

Tap **Hold Spot (10 Min) & Navigate**. Close the Maps tab that opens and come back.

> "When I've parked, I confirm."

Tap **Confirm Parked**.

### 1:10 – Tab 3, Attendant (20 s)

> "The live count needs no sensor. A warden on a round walks past, counts the empty bays and saves. Twenty seconds, then the next lane."

Scroll to **Just walked past?**, tap **-1** once under "Empty car bays", tap **Save Recount**.

> "In a busy lane a shopkeeper can also tap once per car."

Scroll up, tap **+1 Car Entered**.

> "Once a week they also count the cars parked on the main road."

Tap **-5** on the main-road counter, then **Save Main-Road Count**.

### 1:30 – Tab 4, NMC dashboard (25 s)

> "And this is how NMC and traffic police know it is working. Cars on the main-road kerb, before and now. Minutes saved looking for a spot. How full each lane is. These are sample figures today; on a real pilot they come from those attendant counts."

Scroll to "Is it working?" and pause on the before/now bars. Then scroll to "Pilot-to-city rollout".

### 1:55 – Close (10 s)

> "It starts with a few lanes in Dharampeth and Sitabuldi: one printed board per lane and one warden with a phone for the stretch. Then it grows lane by lane. No sensors, no cameras. Thank you."

## If you get extra time

- **3D View** on the driver page (wide window): tap a glowing lane, pick an exact bay, hold it. Good for a "wow" moment, but keep it after the simple flow.
- **Share on WhatsApp** on a held bay: sends the lane, bay and Maps link to a family member.
- **Resident page** (`/resident`): a shopkeeper reports "gate blocked" in one tap and the attendant sees it at once.
- **Simulate Rush Hour** on the NMC page: lanes fill up and the utilisation figure moves.

## Questions judges are likely to ask

**Is this real data?**
No. The five lanes and their counts are samples, and "8.5 minutes saved" is an assumed baseline until real parks are timed. The dashboard marks it "assumed". Say this before they ask.

**What about people without a smartphone?**
The board itself tells them a legal lane is there, and the attendant can wave them in. An SMS or missed-call number is the next step and is not built.

**Who pays the attendant?**
One warden covers several lanes on a round, so this is one post per market area, not one per lane.
Options to offer: the shopkeepers' association (they gain customers who can park), an NMC parking-warden post, or a small parking fee later. This is not decided.

**Why would a driver trust it?**
The lane carries an NMC approval badge, the count is confirmed by a person on the spot, and residents can flag problems. It still needs NMC and traffic police to agree in writing that nobody is fined or towed in a listed lane.

**What stops someone abusing it?**
Staff actions need a PIN, one phone can hold at most six bays at once, holds expire in ten minutes, and requests are rate-limited. A real pilot must also run over HTTPS.

**How does it scale?**
Each new lane is one registration form on the NMC page, one printed board and one phone. The rollout card shows the path from one ward to Nagpur to the eleven Vidarbha districts; that is a plan, not a result.

## If something goes wrong

- **A PIN box appears:** type the PIN and carry on; it takes five seconds.
- **Google Maps does not load (no internet):** say "this opens Maps with directions" and go back to the driver tab.
- **The numbers look odd after a rehearsal:** click **Reset Demo Data** on the NMC page, then save the "before" count again.
