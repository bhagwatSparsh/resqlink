# ResQLink: self-healing disaster SOS platform (100% serverless on AWS)

![AWS](https://img.shields.io/badge/AWS-Serverless-FF9900?logo=amazonaws&logoColor=white)
![AWS Lambda](https://img.shields.io/badge/AWS-Lambda-FF9900?logo=awslambda&logoColor=white)
![DynamoDB](https://img.shields.io/badge/Amazon-DynamoDB-4053D6?logo=amazondynamodb&logoColor=white)
![Cognito](https://img.shields.io/badge/Amazon-Cognito-DD344C?logo=amazonaws&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![AWS SAM](https://img.shields.io/badge/IaC-AWS%20SAM-FF9900?logo=amazonaws&logoColor=white)


Citizens send SOS requests during a disaster. Requests are never lost, are
prioritised automatically, and show up on a responder dashboard with a live map.
If part of the system fails, it recovers by itself.

Open the app at the **AppUrl** printed after `sam deploy` (the API address with
a `/` at the end):

* **Home**: a landing page that explains the project, with a live "one request,
  start to finish" journey showing real queue, dead-letter and saved counts.
* **Get help**: a phone-friendly form (what do you need, how many people,
  location by GPS or by tapping the map). After sending, the person sees their
  request move from "queued" to "visible to responders" and why it got its priority.
* **Emergency message box, type or speak (voice to text)**: right under the "In immediate danger? Call 112"
  notice, a rounded box says "Put your emergency message (Max 2 sentences)". The person can type in it, or tap
  the microphone icon on its right and speak; the words appear in the box as they are heard and can be edited.
  It works in English, Hindi and Tamil. See "Voice typing" below.
* **No signal? It still gets through.** If the phone is offline (or the system is
  busy) when someone presses Send, the request is kept on the phone and an amber
  bar ("1 SOS is saved on this phone") appears on every page. It is sent again
  by itself when the connection returns, when the page is reopened, and every few
  seconds with growing gaps, or at once with the **Send now** button.
* **Hotspots on the map**: when three or more requests that nobody has taken are close together, the
  dashboard draws a dashed ring with "5 waiting", tags each card "Hotspot of 5", and shows "2 hotspots"
  in the summary line (press it to zoom to the biggest one).
* **Escalation alert**: if a critical request is still untaken after 10 minutes, the responder
  alert address gets one more email, and the dashboard card shows a red "Escalated, still
  untaken" tag until someone takes it.
* **Add a photo (optional)**: a person can attach one picture to their SOS. The phone shrinks it
  (about 1000 pixels wide, under 100 KB) and drops the location tags hidden inside it before
  anything is sent. Only signed-in responders can open it ("Show photo" on a request); it is
  deleted after 14 days. If the photo cannot be sent, the SOS goes without it and the person
  is told so.
* **Become a volunteer**: anyone can ask to join (name, email, phone, area, and a tick to
  say the control room may phone them). Nothing happens until the control room approves.
* **Responder dashboard** (sign-in required): live list sorted most urgent first,
  a map with a marker per request, one-tap call and directions, "I'll take this",
  "Mark resolved", and a pipeline strip (queue, processing, saved, dead-letter
  queue) that shows failures and recovery as they happen. The pipeline strip is
  public; the requests, names and phone numbers are only for signed-in responders.
* **How it works** (open it from the three-line **Menu** button): the problem we
  are solving (with the Kerala 2018 example and its source), how a request
  travels through the AWS services with live numbers, why it is built that way,
  and an honest list of what it does not do yet.

The **Menu** button (top right) also has shortcuts to each section of the How it
works page, a live system-status line and a one-tap "Call 112" button.

## Screenshots

<table>
<tr><td align="center" width="50%"><img src="docs/screenshots/01-citizen-sos-form.png" alt="Citizen SOS form"><br><sub><b>Citizen SOS form</b></sub></td><td align="center" width="50%"><img src="docs/screenshots/02-offline-sending.png" alt="Works with no signal"><br><sub><b>Works with no signal</b></sub></td></tr>
<tr><td align="center" width="50%"><img src="docs/screenshots/03-urgency-score.png" alt="Urgency score, with reasons"><br><sub><b>Urgency score, with reasons</b></sub></td><td align="center" width="50%"><img src="docs/screenshots/04-live-map.png" alt="Live map of requests"><br><sub><b>Live map of requests</b></sub></td></tr>
<tr><td align="center" width="50%"><img src="docs/screenshots/05-claim-request.png" alt="Claim a request"><br><sub><b>Claim a request</b></sub></td><td align="center" width="50%"><img src="docs/screenshots/06-hotspots.png" alt="Hotspots on the map"><br><sub><b>Hotspots on the map</b></sub></td></tr>
<tr><td align="center" width="50%"><img src="docs/screenshots/07-escalation-alert.png" alt="Escalation alert"><br><sub><b>Escalation alert</b></sub></td><td align="center" width="50%"><img src="docs/screenshots/08-photo-of-situation.png" alt="Photo of the situation"><br><sub><b>Photo of the situation</b></sub></td></tr>
<tr><td align="center" width="50%"><img src="docs/screenshots/09-control-room.png" alt="Control room: approve volunteers"><br><sub><b>Control room: approve volunteers</b></sub></td><td width="50%"></td></tr>
</table>

## How it works

```
Browser --> HTTP API --> Web Lambda (serves the app: HTML, CSS, JS, Leaflet map)
Responder --sign in--> Amazon Cognito --token--> HTTP API (JWT authorizer) --> API Lambda
Citizen --> HTTP API --> API Lambda --> SQS queue --> Processor Lambda --> DynamoDB
                                           |                 |
                                  (3 failed tries)      SNS alert to responders
                                           v             (CRITICAL / HIGH only)
                                   Dead-letter queue
                                           ^
Recovery Lambda (every minute + on alarm): "is the processor healthy again?
If yes, move the dead-letter messages back to the queue."

CloudWatch alarms (DLQ not empty, processor errors) --> SNS ops email
```

| Piece | Service | Why |
|---|---|---|
| Web app | Same HTTP API + Web Lambda | Serves the SOS form and dashboard over HTTPS (needed for GPS) |
| Intake API | API Gateway (HTTP API) + Lambda | Validates and queues the SOS |
| Never lose a request | SQS + dead-letter queue | Messages wait safely until processed |
| Priority + storage | Lambda + DynamoDB (on-demand) | Scores 0-100 with reasons, saves it |
| Responder alerts | SNS | Email for CRITICAL/HIGH requests |
| Responder login | Amazon Cognito (user pool + JWT authorizer) | Only signed-in responders can read requests or take them; free up to 10,000 users a month |
| Volunteer sign-up | Second DynamoDB table (waiting list, auto-expiring) | Holds requests to join until the control room decides |
| Escalation | EventBridge schedule + Lambda + SNS | Once a minute, finds critical requests nobody has taken and emails responders once |
| Photos | Third DynamoDB table (separate from requests, auto-expiring after 14 days) | Keeps the pictures apart from the list, so the list stays small and fast |
| Detect failure | CloudWatch alarms | Fire when the DLQ fills or errors rise |
| Heal automatically | EventBridge + recovery Lambda | Health check, then replay failed requests |
| Failure demo | SSM parameter (chaos switch) | Turns a simulated outage on and off |

High availability: Lambda, SQS, DynamoDB and API Gateway are all multi-AZ by
default, so there is no server to lose.

## API

| Method and path | Who | What it does |
|---|---|---|
| `POST /sos` | anyone | Send an SOS. Returns `202` with a `requestId` |
| `GET /requests/{id}` | anyone | Progress of one request: status, priority, reasons, time. No name, phone or location |
| `GET /status` | anyone | Queue depth, dead-letter count, saved count, `OK` or `DEGRADED` |
| `GET /requests` | signed-in responder | Dashboard list, highest priority first (`?status=open`) |
| `GET /requests/{id}/photo` | signed-in responder | The photo of one request (small JPEG as base64), or `404` if it has none or has been deleted. Never cached |
| `POST /requests/{id}/claim` | signed-in responder | Take a request (no body: the name comes from the account). `409` if someone else already has it |
| `POST /requests/{id}/release` | the one who took it, or the control room | Give it back (`409` for any other responder) |
| `POST /requests/{id}/resolve` | signed-in responder | Mark a request resolved (pressing it twice is harmless) |
| `POST /volunteers` | anyone | Ask to become a volunteer. Always answers the same thing, whether or not the email is known |
| `GET /volunteers` | control room only | The people waiting to be approved |
| `POST /volunteers/{id}/approve` | control room only | Make the account and return a one-time temporary password (`403` for a plain responder) |
| `POST /volunteers/{id}/decline` | control room only | Decline the request |

The eight signed-in routes need the header `Authorization: Bearer <token>`. Without it the
API answers `401`; with a token from an account that has no role it answers `403`. The
person asking for help never meets a login: sending an SOS and watching its progress stay open.
Asking to become a volunteer stays open too, but gives no access by itself.

SOS body:

```json
{
  "needType": "medical",
  "lat": 11.0168,
  "lon": 76.9558,
  "peopleCount": 3,
  "vulnerable": true,
  "description": "Elderly father is bleeding",
  "contact": "9999999999"
}
```

`needType` is one of: medical, rescue, water, food, shelter, other.

Three optional fields: `photo` (below) and two that make "send it again later" safe (the page uses both):

| Field | Meaning |
|---|---|
| `requestId` | A lowercase UUID chosen by the phone. Sending the same id again never creates a second request: the processor saves each id once and alerts once. If it is left out, the server makes one. |
| `delayedSeconds` | How many seconds the phone waited for a signal (0 to 604800, i.e. one week). The server stores `createdAt = now - delayedSeconds`, so responders see when the person pressed Send, and a phone with a wrong clock cannot distort it. |
| `photo` | One JPEG as base64: at most 120 KB after decoding, at most 2048 by 2048 pixels, and it must be a complete picture. The page sends one that is already shrunk, with its location tags removed. |

### Photos (how it works, and its limits)

* The phone shrinks the picture itself (steps from 1024 pixels wide down to 480, until it is under
  100 KB), draws it fresh (which drops the hidden location tags and fixes sideways phone photos)
  and sends it with the SOS. A see-through PNG gets a white background.
* The API checks the photo (real JPEG, complete, small enough, sensible size) and keeps it in its own table
  under the request's id for 14 days. The queue message only says "has a photo", never the picture.
* **The SOS always comes first.** If the photo is rejected, or the daily limit of 300 photos is used
  up, the request is still accepted (`202`) and the reply says `"photo": "not_attached"` with a
  plain-words note. On a very slow connection the page tries twice with the photo, then sends the
  SOS without it.
* Only a signed-in responder can fetch a photo, one request at a time, when they press **Show
  photo**. The open progress lookup never shows it or even says one exists. The page keeps fetched
  photos in memory only and forgets them when the responder signs out.
* **Limits (stated honestly):** one photo per request. Nobody (and no software) checks what the photo
  shows. It is deleted by DynamoDB's expiry, which can run up to a couple of days late, so
  "14 days" means "about 14 days". `MAX_PHOTOS_PER_DAY` (default 300) is the safety limit and can
  be changed under the API function's `Environment` in `template.yaml`. The first deploy that includes photos creates the photos table
  and needs `sam deploy`.

### Responder login (Amazon Cognito)

Accounts are made by the control room; nobody gets one by signing up. (A person can *ask*:
see "Becoming a volunteer" below.) Each account has a role:

| Role | Can do |
|---|---|
| `Responders` (volunteers, field teams) | see the list, take a request, give back their own, resolve |
| `ControlRoom` (district control room) | everything a responder can, and **Reassign**: give back a request someone else took |

* **API Gateway checks the token before any code runs.** A JWT authorizer on exactly the four
  responder routes checks the signature, issuer, audience and expiry. The API Lambda then reads
  the role from the token (`cognito:groups`) and refuses accounts with no role (`403`). The role
  and the name come from the token, never from the request body, so a browser cannot claim to be
  someone else.
* **The page** shows a sign-in card instead of the dashboard until you sign in. Tokens are kept
  in `sessionStorage` (cleared when the tab closes) and renewed by themselves (tokens last 1 hour,
  the renewal lasts 1 day, so a responder signs in again each day). The password is never stored.
  Signing out clears everything.
* **The pool settings** (`template.yaml`): sign-in by email, accounts created by an admin only,
  passwords of at least 10 characters with an uppercase letter, a lowercase letter and a number.

Make accounts after deploying (the tool reads the user pool from the stack; the password is typed
hidden and never printed or saved):

```powershell
py scripts\make_user.py create you@example.org --role control-room --name "Control room"
py scripts\make_user.py create priya@example.org --role responder --name "Priya"
py scripts\make_user.py list                      # who has an account, with what role
py scripts\make_user.py disable priya@example.org # lock an account (enable undoes it)
```

Running `create` again for an existing email sets a new password and the role you give. This is
also how a lost temporary password is replaced, and how the first control-room account is made.

### Becoming a volunteer (and how the control room approves)

A new person cannot sign up for themselves, and the control room does not have to use a
terminal for every new volunteer. The path is:

1. **They ask.** The **Become a volunteer** page (Menu, or the link on the sign-in card) takes a
   name, email, phone number, the area they can help in, an optional note, and a tick that lets
   the control room phone them. It is open to anyone and gives no access.
2. **The control room decides.** Signed in as control room, the dashboard shows a
   **Volunteer requests** list with a call link for each person. **Approve** or **Decline**
   (Decline asks for a second press, because a declined person cannot ask again for two weeks).
3. **Approve makes the account.** It creates a `Responders` account (never a control-room one)
   and shows a **temporary password once**. The control room phones it to the volunteer.
   Nothing is emailed.
4. **The volunteer signs in** with their email and that password. Cognito then asks for a new
   one, the page shows a **Choose your password** card, and from then on only they know it.

What keeps this safe:

* **Only the control room can see the list or decide.** Both are checked on the server (`403`
  for a plain responder), not just hidden on the page. The page does not even ask for the list
  unless the account is control room.
* **Exactly one approval wins.** Approve first takes a short lock with one conditional write, so
  two control-room users pressing it together cannot both create the account or both see a password.
* **The temporary password is shown once and kept nowhere.** It is not stored in the table, not
  written to the logs and not kept in the browser (the page wipes it when you press Done or after
  10 minutes). The reply carries `Cache-Control: no-store`.
* **An email that already has an account is left alone.** Approving it changes nothing and says so,
  so the form cannot be used to take over or reset someone's account.
* **The form cannot be used to find out who has an account.** The reply is always the same.
  A hidden field catches simple scripts, at most 300 people can be waiting at once, and the route
  has its own tight rate limit.
* **The waiting list cleans itself.** Waiting requests are deleted after 60 days, decided ones
  after 14 days (DynamoDB time-to-live).
* **Control-room accounts are only ever made with `scripts/make_user.py`.** Nobody can be
  approved into that role from the page.

Honest limits: a person who was declined is silently ignored if they ask again within 14 days.
A temporary password stays valid for 7 days (Cognito's default); if it is lost or expires, the
control room resets it with `py scripts\make_user.py create <email> --role responder`. The
control room should phone the person before approving: an email address on a form proves nothing.
These limits come from keeping the project small. The sign-up rules are tested with a fake
Cognito and fake DynamoDB, and the screens in a real browser; the live AWS behaviour is
exercised by the deploy test in Step 4.

### Taking a request (volunteer assignment)

A request moves through three states: `OPEN` (waiting for a responder), `ASSIGNED`
(a responder has it) and `RESOLVED`. On the dashboard a signed-in responder presses
**I'll take this**.

* **Only one winner.** The claim is one conditional write in DynamoDB ("only if it
  is still OPEN"), so when two responders press the button at the same moment
  exactly one succeeds and the other is told who got it (`409`). There is no
  separate "check, then write" step that two people could slip between.
* **Only the owner can release, and the control room can reassign.** The owner is the
  account (its unique id), not a typed name, so two people with the same name cannot
  release each other's requests. Anyone signed in can mark a request resolved; the
  request keeps who resolved it.
* **A responder who goes silent does not block a request.** After 30 minutes
  (`STALE_CLAIM_SECONDS`) the card shows the claim as quiet and another responder
  can **Take over**. Pressing the button again renews your own claim.
* **The list is ordered for coordination:** requests nobody has taken come first
  (most urgent first), then taken ones, then resolved ones.
* **The person who asked for help** sees "A responder has taken your request"
  as a new step on their tracker. The responder's name is not shown to them.
* **Limits.** Anyone with an account can see every request and phone number, so accounts
  must only go to people the control room trusts (there are no per-district views). A
  disabled account cannot sign in again, but a token it already holds keeps working for up
  to an hour, because the API checks the token's signature rather than asking Cognito each time.

### Hotspots (how it works, and its limits)

* It happens in the responder's browser only: nothing is stored, no AWS service is involved, and no
  priority score changes. The dashboard already has the list of requests; the page works out which of
  the **waiting** ones (not taken, not resolved) are close together.
* A hotspot is **3 or more** waiting requests that are all within **150 m** of the same spot, so any two
  of them are at most 300 m apart. The biggest groups are found first, and a request is in at most one hotspot.
* The ring is drawn in real metres (it grows when you zoom in) and takes the colour of the most urgent
  request inside it. Its count and the card tags update as requests are taken (a taken request leaves
  the hotspot; if fewer than three are left waiting, the ring disappears) and when they are given back.
* The ring count can be pressed (or reached with the keyboard and opened with Enter or Space) to zoom in.
* **Limits (stated honestly):** it trusts the location each phone reports (GPS can be off by tens of
  metres indoors). A person who sends several requests from the same spot counts several times. It only
  looks at what the dashboard has loaded (up to 1,000 requests). On a phone the map key leaves out the
  hotspot row, because a small map has no room for it.

### Escalation alert (how it works, and its limits)

* The first alert (when a CRITICAL or HIGH request is saved) already exists. This is the second one:
  **"nobody has taken this yet"**. A small function (`src/escalation/app.py`) wakes every minute
  (EventBridge) and looks for requests that are CRITICAL, still OPEN, and were saved more than
  `ESCALATE_AFTER_MINUTES` ago (default **10**).
* For each one it first marks the request (`escalatedAt`) with a DynamoDB conditional write that
  only succeeds while the request is still open and not yet marked, then sends one email to the
  responder topic. So a request is escalated **at most once**, and if a responder takes it in the same
  second, no email goes out. If the email cannot be sent, the mark is removed and the next minute tries again.
* At most 10 emails go out in one run. A request that is taken is never escalated. A request that was
  taken and later given back counts as untaken again (and is escalated, once, if it never was).
* The time is counted from when the system saved the request (what responders can see), not from the
  phone's clock, so a phone that was offline for hours does not cause an instant alert.
* The dashboard shows a red **"Escalated, still untaken"** tag on the card until it is taken.
* **To change the wait** (for a demo, say 2 minutes): edit `ESCALATE_AFTER_MINUTES` under
  `EscalationFunction` in `template.yaml` (1 to 1440), then run `sam deploy`. Set it back afterwards.
* **To try it:** send an SOS that scores CRITICAL (medical, with children or elderly), do not take it,
  and wait for the time to pass. The email arrives at the alert address, and the tag appears on the dashboard.
* **Limits (stated honestly):** it is one email, not a call or a text, and it only helps if someone is
  reading that inbox. It checks once a minute, so it can be up to a minute late. It does not repeat. It
  only sees requests that are already saved (a request stuck in the queue is covered by the dead-letter
  alarm and the recovery function). It reads the whole requests table once a minute, which costs
  fractions of a cent at demo size; a real deployment with many requests would read from an index instead.

### Voice typing (how it works, and its limits)

* **Where it is:** the message box at the top of **Get help**, between the "In immediate danger? Call 112"
  notice and the first section ("What do you need?"). It is the same optional description that used to be
  under "What is happening?" in the "Who needs help?" section; it is sent exactly the same way.
* The microphone icon inside the box uses the browser's built-in speech recogniser (the Web Speech API:
  `SpeechRecognition` / `webkitSpeechRecognition`). There is no AWS service behind it, so it adds no cost.
  The page is served by the Web Lambda, so run `sam build` and `sam deploy` once to publish it; the only
  server-side change is that the `Permissions-Policy` header now says `microphone=(self)` as well as
  `geolocation=(self)`.
* Tap the microphone and speak. The icon turns into a blue circle with a white square (tap it to stop), and the
  words appear in the box as they are heard. It keeps listening through short pauses. The limits are
  **60 seconds** per tap and the box's **500 characters** (it stops by itself when the box would be full, and
  a word is never cut in half). Spaces are tidied, each sentence starts with a capital letter and the text ends
  with a full stop. The person can edit the text afterwards, and tapping the microphone again adds more.
  If the SOS is sent while the microphone is still on, it is switched off and the words already in the box are sent.
* The box grows with the text (up to a few lines). An "x of 500" counter appears only when the box is nearly full.
* **"Voice language"** (English (India), Hindi or Tamil) is chosen under the box.
* **About "Max 2 sentences":** that is the hint written in the box. The page does not cut a longer message; the
  real limits are the 60 seconds and the 500 characters above.
* If the microphone is blocked, there is no microphone, or there is no internet, the page says so in plain
  words and the person types instead.
* **Limits (stated honestly):** it works in **Chrome and Edge** (and some other browsers); where the browser
  has no recogniser (Firefox, for example) the microphone is greyed out with a note, and typing still works.
  Chrome and Edge send the audio to their own online speech services to get the text, so it needs a connection
  (it does not work offline). ResQLink itself never records, uploads or stores the voice; only the final text goes
  in the SOS, like typed text. Accuracy depends on the browser, the accent and the noise, so the person is asked to
  check the text. Some phones send the same words more than once; the page removes those repeats. Phones show a
  one-time "allow microphone" prompt.
* A heavier alternative would be Amazon Transcribe (an AWS service). It would need audio uploaded to S3 or a
  public sign-in for the microphone page, adds cost and moving parts, and is not used here.

### Offline-tolerant sending (how it works, and its limits)

* The request and its id are written to the phone's `localStorage` (`resqlink.outbox`,
  at most 5 waiting, entries older than a week are dropped) **before** anything is sent.
* Retries happen on: the browser's `online` event, opening or returning to the page,
  a timer (3, 5, 8, 13, 20, 30, 45, then 60 seconds, with a little random spread so
  phones that reconnect together do not all knock at once), and the Send now button.
* A reply of 408, 429, 5xx or "no connection" is retried. A 400 means the system will
  never accept the request, so it is not kept and the person is told.
* **Limits (stated honestly):** it retries only while the page is open or when it is
  opened again, because there is no background sync. The page itself must already be
  loaded: opening it with no signal at all needs a service worker (a possible future
  addition). If the browser blocks storage, the request is kept in memory and the page
  says to leave it open. An SMS fallback is not included (it costs money and needs
  telecom registration in India).
* This change touches the API Lambda, so run `sam deploy` after updating. The page
  works with the old API too (it ignores the two extra fields), but then a retry
  could be saved twice and the saved time would be the arrival time.

## Cost safety (read this first)

* Create the AWS account with the **Free plan**, never the Paid plan.
* Do **not** create EC2, RDS, NAT Gateway or load balancer resources.
* Do **not** join an AWS Organization (your credits expire immediately).
* This template uses only pay-per-request services, and API throttling is on.
* The Free plan closes the account after 6 months or when credits run out.
  Keep this code in GitHub so you can redeploy.
* When you are done: `sam delete` (see the last step).

## Step 1: Local checks (no AWS account needed)

```bash
cd resqlink
pip install -r tests/requirements-dev.txt   # on Windows use: py -m pip install ...
python -m unittest discover -s tests -v     # expect: 255 tests, OK
node --test tests/js/logic.test.js          # optional (needs Node): 103 tests
cfn-lint template.yaml                       # expect: no output
```

## Step 2: Set up your laptop for AWS

1. Install the **AWS CLI v2** and the **AWS SAM CLI** (search "install AWS CLI"
   and "install AWS SAM CLI" in the AWS docs for your operating system).
2. In the AWS console, create an **IAM user** (not root) with the
   `AdministratorAccess` policy, then create an **access key** for CLI use.
   Never put these keys in GitHub or share them.
3. Run `aws configure` and enter the key, the secret, region `ap-south-1`
   (Mumbai) and output format `json`.
4. Check it works: `aws sts get-caller-identity`

## Step 3: Deploy

```bash
sam validate --lint
sam deploy --guided      # no "sam build" needed: the code has no dependencies
```

Answers for `--guided`:

* Stack name: `resqlink`
* Region: `ap-south-1`
* AlertEmail: your email (confirm the two SNS emails AWS sends you), or leave empty
* Confirm changes before deploy: `N`
* Allow SAM CLI IAM role creation: `Y`
* Disable rollback: `N`
* "ApiFunction has no authentication, is this okay?": `y`
* Save arguments to samconfig.toml: `Y`

When it finishes, copy the **ApiUrl** and **AppUrl** from the Outputs. Later
deploys are just `sam deploy` (your answers are saved in `samconfig.toml`).

The first deploy that includes login also creates the Cognito user pool. After it
finishes, make your first accounts (see "Responder login" above), otherwise nobody
can open the dashboard:

```powershell
py scripts\make_user.py create you@example.org --role control-room --name "Control room"
```

## Step 4: Try the app

Open the **AppUrl** in a browser (phone or laptop). Send an SOS on the
**Get help** tab, then switch to **Responder dashboard**, sign in, and watch it appear.

To try the volunteer path (use made-up details): open `AppUrl#volunteer` and send a request;
sign in as the control room, open **Volunteer requests** and press **Approve**; copy the
temporary password; in a private window sign in with the new email and that password, then
choose your own password.

To try hotspots: send three made-up requests from the same spot (for example three presses of "Use my
location" from one place, or tap the same spot on the map). Sign in as a responder: a dashed ring with
"3 waiting" appears, and taking one of them makes it disappear.

To try the escalation alert: send a made-up medical SOS with "children or elderly" ticked, do not
take it, and after the wait (10 minutes unless you changed it) an "[ESCALATION]" email arrives and the card
shows a red "Escalated, still untaken" tag.

To try voice typing: on **Get help** tap the microphone in the message box in Chrome or Edge, allow the
microphone, and speak a few sentences (made-up details only). Tap the blue square to stop, check the text, and send.

To try photos (made-up scene only): on **Get help** choose a picture under "Photo", send the SOS,
then sign in as a responder and press **Show photo** on that request.

The same API can be called by hand (the open routes need no sign-in):

Replace `API` with your ApiUrl.

**Mac / Linux / Git Bash**

```bash
API=https://xxxxxxxx.execute-api.ap-south-1.amazonaws.com

curl -X POST $API/sos -H "content-type: application/json" \
  -d '{"needType":"medical","lat":11.0168,"lon":76.9558,"peopleCount":3,"vulnerable":true,"description":"Elderly father is bleeding"}'

curl $API/status
curl -i $API/requests          # 401: the list needs a sign-in

# with a token (the app client id is in the stack outputs as UserPoolClientId)
TOKEN=$(aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH --client-id CLIENT_ID \
  --auth-parameters USERNAME=you@example.org,PASSWORD='your-password' \
  --query AuthenticationResult.IdToken --output text)
curl $API/requests -H "Authorization: Bearer $TOKEN"
```

**Windows PowerShell**

```powershell
$API = "https://xxxxxxxx.execute-api.ap-south-1.amazonaws.com"

Invoke-RestMethod -Method Post -Uri "$API/sos" -ContentType "application/json" `
  -Body '{"needType":"medical","lat":11.0168,"lon":76.9558,"peopleCount":3,"vulnerable":true,"description":"Elderly father is bleeding"}'

Invoke-RestMethod "$API/status"

# the list needs a token (the app client id is in the stack outputs as UserPoolClientId)
$TOKEN = aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH --client-id CLIENT_ID `
  --auth-parameters "USERNAME=you@example.org,PASSWORD=your-password" `
  --query AuthenticationResult.IdToken --output text
Invoke-RestMethod "$API/requests" -Headers @{ Authorization = "Bearer $TOKEN" }
```

Expected: the POST returns `status: QUEUED`. A few seconds later `/requests`
(with the token) shows it with `priorityLevel: CRITICAL`, and (if you set an email)
a responder alert arrives. Without the token `/requests` answers `401`.

## Step 5: Try the failure and recovery by hand

The stack name is `resqlink`, so the switch is `/resqlink/chaos`.

```bash
# 1. Break the processor (simulated outage)
aws ssm put-parameter --name /resqlink/chaos --value on --overwrite --type String

# 2. Send a few SOS requests. They are accepted and wait safely in the queue.
#    (the processor cache is 10 seconds, so wait ~15 s after step 1)
# 3. Watch $API/status: queueInFlight rises, then after ~1-2 minutes
#    deadLetterCount rises and health becomes DEGRADED. The alarm email arrives.

# 4. "Fix" the system
aws ssm put-parameter --name /resqlink/chaos --value off --overwrite --type String

# 5. Do nothing else. Within about a minute the recovery Lambda sees the
#    processor is healthy, replays the dead-letter queue, and every request
#    appears in $API/requests. health returns to OK.
```

Logs for any function: `sam logs --stack-name resqlink --name RecoveryFunction --tail`
(also `ProcessorFunction`, `ApiFunction`).

## Step 5b: The automatic failure experiment (the evidence)

`experiments/failure_test.py` runs Step 5 for you and measures it. It needs only
Python and the `aws` command you already use, and sends made-up test requests
(labelled `[TEST ...]`, marked resolved afterwards). Reading the list and marking the
test requests resolved are for signed-in responders, so the script signs in with a
responder account: pass `--user`, and it asks for the password (hidden), or reads it
from the `RESQLINK_PASSWORD` variable. It keeps only the token, renews it by itself,
and never writes the password anywhere. Sending the SOS requests needs no account.

```powershell
py experiments\failure_test.py --user you@example.org --check    # safe: checks everything, sends nothing
py experiments\failure_test.py --user you@example.org            # one full run, about 5 minutes
py experiments\failure_test.py --user you@example.org --runs 3   # three runs, with min / median / max
py experiments\failure_test.py --off                             # panic button: switch the failure off (no sign-in needed)
```

One run: sends a few normal requests (baseline), switches the processor OFF,
sends 30 more during the outage, waits until they all sit in the dead-letter
queue, switches the processor back ON, and then touches nothing. The recovery
Lambda has to notice and replay them by itself. The script reports:

| Number | Meaning |
|---|---|
| Requests lost | accepted by the API, but neither saved nor in any queue. The claim is 0 |
| Peak dead-letter queue | how many failed requests piled up |
| Outage start to first dead-letter | how quickly the failure shows up in the system's own counters |
| Fix to first held-back request saved / to everything saved | how long self-healing takes. Measured from the **saved count** (exact), not the dead-letter counter, which AWS only keeps approximately and which lags by 5 to 20 seconds. The recovery job runs once a minute, so expect up to about a minute |
| Held-back requests saved within 30 s | shows whether one redrive was enough or some requests needed a second round |
| Outage-request delay | how late the requests were saved (delayed, never dropped) |
| API answer time during the outage | citizens do not notice the outage at intake |
| Requests that came back changed | field-by-field comparison of what was sent and what was saved |

The three real runs on the live stack (11 Oct 2026) are kept in `experiments/recorded/`
(timeline and summary for each). `tests/test_experiment.py` re-derives their recovery
times, so the numbers on the slides can be checked. In those runs: 0 requests lost out of
120, every request saved 16 to 62 seconds after the fix (median 19), and in one run 9 of
30 requests bounced back to the dead-letter queue once and waited for the next
one-minute check. (The first version of the script reported 25 to 71 seconds because it
waited for the lagging dead-letter counter; that was corrected.)

Results go to `experiments/results/` (a timeline `.csv` and a summary `.json` per run).
The failure is **always** switched back off when the script ends, including on Ctrl+C.

What this does and does not show: it shows that a total processing outage of a few
minutes loses nothing and heals without a human. It does not test an outage of
SQS, DynamoDB or API Gateway themselves (those are AWS's own multi-AZ services),
and it is a simulated failure, not a real one. The plain "write straight to the
database" design is only discussed, not measured.

## Security notes

* The page only loads scripts from itself (strict Content-Security-Policy),
  and everything from the API is shown as plain text, never as HTML.
* The list of requests (names, phone numbers, locations) and the claim, release and
  resolve actions are behind a **login** (Amazon Cognito). Accounts are made only by
  the control room (with `scripts/make_user.py`, or by approving a volunteer request); there
  is no self sign-up. Without a valid token the API answers `401`, and the page makes no call
  for the list at all.
  The open routes show nothing private: `/status` has counts only, and
  `/requests/{id}` has progress only (no name, phone or location).
* Photos are not public: only a signed-in responder can fetch one, the answer is marked
  "do not cache", they are stored in a separate table and are deleted after about 14 days. The
  phone removes the location tags before sending. The page's security policy still allows
  images only from itself and from `data:` addresses.
* Voice typing: the page may use the microphone only when you tap the button (the browser asks first). The
  audio goes to the browser's own speech service, not to ResQLink or AWS; ResQLink keeps only the text.
* The password goes from the browser straight to Cognito (the page's security policy
  allows that one address) and is not stored. The sign-in token lives in
  `sessionStorage` only. Cognito's free tier covers 10,000 users a month.
* Still true: use made-up data in a demo. Do not enter real personal details.
* Map pictures come from OpenStreetMap's public tile server, with Esri's as the
  backup. On load the page asks each for one tile and uses the first that
  answers properly (a server that blocks us still sends a picture, so a failed
  image alone would not tell us). Both need to know which site is asking, so
  tile requests (and only those) send this site's address as the referrer.
  This is fine for a demo; a real deployment would use a paid tile provider.
* The API is throttled (20 requests per second per route) so a flood cannot
  run up a bill.

## Step 6: Clean up when you are done

```bash
sam delete --stack-name resqlink
```

## Project layout

```
template.yaml            all AWS infrastructure (SAM)
src/web/app.py           serves the app (allow-list of files, security headers)
src/web/static/          index.html, styles.css, app.js (page), logic.js (testable
                         logic, including the voice-typing text rules), config.js (the Web Lambda adds the sign-in settings
                         to it when it serves it), fonts.css (Big Shoulders Display and
                         Instrument Sans embedded, OFL licence), contours.svg (map
                         texture), Leaflet 1.9.4 (bundled)
src/api/app.py           HTTP API routes
src/processor/app.py     queue consumer: score, save, alert
src/processor/scoring.py priority rules (pure Python)
src/recovery/app.py      health check and dead-letter redrive
src/escalation/app.py    emails responders again when a critical request is still untaken
experiments/failure_test.py  the automatic failure experiment (Step 5b); recorded/ = real results
scripts/make_user.py     create, list, disable accounts (Cognito); also the way to reset a password
tests/                   255 Python tests (mocked AWS and Cognito) + 103 JavaScript tests
```

## Team

Built as an AWS Cloud course project by:

- **Sparsh Y. Bhagwat** · [GitHub](https://github.com/bhagwatSparsh)
- Sidharth Jain
- Samarth Bhatnagar
